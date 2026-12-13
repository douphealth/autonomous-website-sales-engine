"""Phase 5: pitch templates and claims, queue/approve/send, dry run, caps and warm-up, dedupe, suppression,
SMS consent, unsubscribe tokens and links, follow-ups and the channel adapters. Offline: providers are
``httpx.MockTransport`` handlers or fake SMTP objects; addresses are reserved/fictional."""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import smtplib
import ssl
from datetime import timedelta
from typing import Any, cast
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from wse.app.models import (
    BusinessLead,
    Channel,
    ConversionEvent,
    ConversionKind,
    LeadTransition,
    OutreachMessage,
    OutreachStatus,
    Suppression,
    SuppressionKind,
    WebsiteStatus,
    new_id,
)
from wse.app.outreach import (
    ChannelError,
    ConfigError,
    DryRunChannel,
    MissingSecretError,
    OutboundMessage,
    OutreachNotEligible,
    ResendChannel,
    SmtpChannel,
    TwilioSmsChannel,
    approve,
    build_channels,
    guards,
    make_unsubscribe_token,
    queue_outreach,
    record_sms_consent,
    rerender,
    schedule_followups,
    send_due,
    suppress,
    unsubscribe,
    unsubscribe_url,
    verify_unsubscribe_token,
)
from wse.app.outreach.orchestrator import warmup_cap
from wse.app.outreach.payments import apply_payment_event
from wse.app.outreach.tokens import LINK_TOKEN, body_link_valid
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode
from wse.sales import compliance as engine_compliance

from .factories import make_campaign
from .test_phase5_support import (
    INDEPENDENT_SEARCH,
    LIVE_NOW,
    OPERATOR_ADDRESS,
    REPLY_SECRET,
    WEEKEND,
    HttpEmailStandIn,
    Recorder,
    dry_settings,
    json_body,
    live_settings,
    refuse,
    seed_lead,
)

TWILIO_SID = "AC" + "1" * 32


async def _fresh(session: AsyncSession, message: OutreachMessage) -> OutreachMessage:
    found = await session.get(OutreachMessage, message.id, populate_existing=True)
    assert found is not None
    return found


async def _lead(session: AsyncSession, lead: BusinessLead) -> BusinessLead:
    found = await session.get(BusinessLead, lead.id, populate_existing=True)
    assert found is not None
    return found


@pytest.fixture
def deliverable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let reserved fixture addresses pass the live deliverability gate (the transport is mocked anyway)."""
    monkeypatch.setattr(guards, "is_reserved_destination", lambda address, channel: False)


# --- unsubscribe tokens --------------------------------------------------------------------------------------

def test_unsubscribe_tokens(settings: Settings) -> None:
    s = dry_settings(settings)
    mid = new_id()
    token = make_unsubscribe_token(mid, s)
    assert verify_unsubscribe_token(token, s) == mid
    assert REPLY_SECRET not in token
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
    assert verify_unsubscribe_token(tampered, s) is None
    assert verify_unsubscribe_token(token, dataclasses.replace(s, reply_webhook_secret="another-secret")) is None
    assert verify_unsubscribe_token("garbage", s) is None
    no_secret = dataclasses.replace(s, reply_webhook_secret=None, stripe_webhook_secret=None)
    assert verify_unsubscribe_token(token, no_secret) is None
    with pytest.raises(MissingSecretError):
        make_unsubscribe_token(mid, no_secret)
    placeholder = unsubscribe_url(mid, no_secret, allow_unsigned=True)
    assert placeholder.endswith("/u/unsigned." + mid)
    assert verify_unsubscribe_token("unsigned." + mid, s) is None
    with pytest.raises(ValueError):
        make_unsubscribe_token("not-a-message-id", s)
    # Falls back to the Stripe webhook secret when no reply secret is configured.
    stripe_only = dataclasses.replace(no_secret, stripe_webhook_secret="whsec_fixture")
    assert verify_unsubscribe_token(make_unsubscribe_token(mid, stripe_only), stripe_only) == mid


# --- templates and claims ------------------------------------------------------------------------------------

async def test_pitch_is_neutral_without_independent_search(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session)  # NO_SITE, but no independent search evidence
    message = await queue_outreach(session, lead, dry_settings(settings))
    assert message.variant == "neutral"
    assert "I built a free preview website for Example Plumbing 1" in message.body
    assert "couldn't find" not in message.body


async def test_no_website_claim_needs_independent_search(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    verified = await seed_lead(session, i=1, evidence=[INDEPENDENT_SEARCH])
    message = await queue_outreach(session, verified, s)
    assert message.variant == "no_site_verified"
    assert "couldn't find one" in message.body

    not_no_site = await seed_lead(session, i=2, evidence=[INDEPENDENT_SEARCH],
                                  website_status=WebsiteStatus.UNRESOLVED)
    assert (await queue_outreach(session, not_no_site, s)).variant == "neutral"

    failed_search = await seed_lead(session, i=3, evidence=[{**INDEPENDENT_SEARCH, "outcome": "transient"}])
    assert (await queue_outreach(session, failed_search, s)).variant == "neutral"

    vetoed = await seed_lead(session, i=4, evidence=[
        INDEPENDENT_SEARCH, {"kind": "search_site", "source": "http", "outcome": "first_party"}])
    assert (await queue_outreach(session, vetoed, s)).variant == "neutral"


async def test_pitch_personalization_and_can_spam_footer(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings, operator_sender_name="Alex Fixture")
    lead = await seed_lead(session, city="EXAMPLEVILLE")
    message = await queue_outreach(session, lead, s)
    assert message.subject == "A free website preview for Example Plumbing 1"
    assert "Example Plumbing 1 in Exampleville" in message.body
    assert f"http://localhost:8000/preview/{lead.slug}" in message.body
    assert f"http://localhost:8000/shots/{lead.slug}.png" in message.body
    assert "Fixture Web Studio" in message.body and OPERATOR_ADDRESS in message.body
    assert "Alex Fixture" in message.body
    assert "commercial message" in message.body
    assert body_link_valid(message.body, message.id, s)
    assert engine_compliance.validate(message.subject or "", message.body, "email") == []
    assert message.body.isascii()


async def test_business_name_is_not_read_as_our_claim(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session, name="#1 Guaranteed Plumbing")
    message = await queue_outreach(session, lead, dry_settings(settings))
    assert "#1 Guaranteed Plumbing" in message.body


# --- queue and approval --------------------------------------------------------------------------------------

async def test_queue_is_idempotent_and_needs_approval(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings, require_approval=True)
    lead = await seed_lead(session)
    message = await queue_outreach(session, lead, s)
    assert message.status == OutreachStatus.QUEUED and message.touch == 1 and message.dry_run
    assert message.idempotency_key == f"outreach:{lead.id}:email:1"
    assert lead.state == LeadState.OUTREACH_QUEUED and lead.reason_code == ReasonCode.QUEUED
    again = await queue_outreach(session, lead, s)
    assert again.id == message.id
    assert await session.scalar(select(func.count()).select_from(OutreachMessage)) == 1
    await session.commit()

    report = await send_due(session, s, now=LIVE_NOW)
    assert report.sent_dry_run == 0  # QUEUED is not sent before approval
    assert await approve(session, [message.id, message.id, new_id()]) == 1
    assert await approve(session, [message.id]) == 0
    assert await approve(session, []) == 0
    await session.commit()
    report = await send_due(session, s, now=LIVE_NOW)
    assert report.sent_dry_run == 1

    auto = await seed_lead(session, i=2)
    assert (await queue_outreach(session, auto, dry_settings(settings))).status == OutreachStatus.APPROVED


async def test_queue_preconditions(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    pitched = await seed_lead(session, i=1, state=LeadState.PITCHED)
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, pitched, s)
    assert err.value.reason == "state"
    no_preview = await seed_lead(session, i=2, preview=False)
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, no_preview, s)
    assert err.value.reason == "no_preview"
    assert no_preview.state == LeadState.ENRICHED
    live_no_secret = live_settings(settings, reply_webhook_secret=None)
    with pytest.raises(MissingSecretError):
        await queue_outreach(session, await seed_lead(session, i=3), live_no_secret)


# --- dry run -------------------------------------------------------------------------------------------------

async def test_dry_run_never_calls_a_provider(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings, resend_api_key="re_fixture", twilio_account_sid=TWILIO_SID, twilio_auth_token="t",
                     twilio_from_number="+16145550100", smtp_host="smtp.example.com")
    lead = await seed_lead(session)
    message = await queue_outreach(session, lead, s)
    await session.commit()
    recorder = Recorder(refuse)
    client = recorder.client()
    report = await send_due(session, s, channel=ResendChannel("re_fixture", http=client), now=WEEKEND)
    assert recorder.requests == []
    assert report.mode == "dry_run" and report.sent_dry_run == 1 and report.sent == 0
    sent = await _fresh(session, message)
    assert sent.status == OutreachStatus.SENT_DRY_RUN and sent.provider == "dry_run" and sent.dry_run
    assert sent.sent_at == WEEKEND  # the send window applies to live sends only
    fresh = await _lead(session, lead)
    assert fresh.state == LeadState.PITCHED and fresh.reason_code == ReasonCode.SENT_DRY_RUN
    channels = build_channels(s, http=client)
    assert all(isinstance(c, DryRunChannel) for c in channels.values())


# --- caps and warm-up ----------------------------------------------------------------------------------------

def test_warmup_cap() -> None:
    assert [warmup_cap(25, day) for day in range(6)] == [5, 10, 15, 20, 25, 25]
    assert warmup_cap(3, 0) == 3
    assert warmup_cap(0, 7) == 0


async def test_daily_cap_with_warmup(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings, daily_send_cap=25)
    for i in range(1, 8):
        await queue_outreach(session, await seed_lead(session, i=i), s)
    await session.commit()
    first = await send_due(session, s, now=LIVE_NOW)
    assert (first.cap, first.sent_dry_run, first.deferred) == (5, 5, 2)
    later = await send_due(session, s, now=LIVE_NOW + timedelta(hours=2))
    assert (later.sent_today_before, later.sent_dry_run, later.deferred) == (5, 0, 2)
    next_day = await send_due(session, s, now=LIVE_NOW + timedelta(days=1))
    assert (next_day.cap, next_day.sent_today_before, next_day.sent_dry_run) == (10, 0, 2)


async def test_daily_send_cap_setting(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings, daily_send_cap=2)
    for i in range(1, 4):
        await queue_outreach(session, await seed_lead(session, i=i), s)
    await session.commit()
    report = await send_due(session, s, now=LIVE_NOW)
    assert (report.cap, report.sent_dry_run, report.deferred) == (2, 2, 1)
    limited = await send_due(session, dry_settings(settings, daily_send_cap=10), now=LIVE_NOW, limit=0)
    assert limited.sent_dry_run == 0 and limited.deferred == 1


# --- dedupe and suppression ----------------------------------------------------------------------------------

async def test_one_active_sequence_per_address_and_domain(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    first = await seed_lead(session, i=1, name="Shared Plumbing", email="owner@shared-plumbing.invalid")
    await queue_outreach(session, first, s)

    same_address = await seed_lead(session, i=2, email="Owner@Shared-Plumbing.invalid")  # another campaign
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, same_address, s)
    assert err.value.reason == "duplicate_sequence"
    assert same_address.state == LeadState.DISQUALIFIED and same_address.reason_code == ReasonCode.DUPLICATE

    # Another address at the business's own domain (it spells the name): held for review, not disqualified.
    same_domain = await seed_lead(session, i=3, name="Shared Plumbing", email="office@shared-plumbing.invalid")
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, same_domain, s)
    assert err.value.reason == "duplicate_domain" and same_domain.state == LeadState.ENRICHED

    # Free-mail domains are shared by unrelated businesses: only the exact address counts.
    free_a = await seed_lead(session, i=4, email="fixture-lead-4@gmail.com")
    free_b = await seed_lead(session, i=5, email="fixture-lead-5@gmail.com")
    await queue_outreach(session, free_a, s)
    await queue_outreach(session, free_b, s)


async def test_possibly_delivered_message_still_blocks_another_lead(session: AsyncSession,
                                                                    settings: Settings) -> None:
    """A live message whose delivery is unknown may have reached the inbox: it counts as contact."""
    live = live_settings(settings)
    first = await seed_lead(session, i=1, email="owner@unknown-plumbing.invalid")
    message = await queue_outreach(session, first, live)
    message.status, message.error = OutreachStatus.FAILED, "delivery unknown: provider timed out after sending"
    await session.commit()
    other = await seed_lead(session, i=2, email="owner@unknown-plumbing.invalid")
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, other, live)
    assert err.value.reason == "duplicate_sequence"


async def test_live_dedupe_ignores_dry_run_history(session: AsyncSession, settings: Settings) -> None:
    dry = dry_settings(settings)
    old = await seed_lead(session, i=1, email="owner@rerun-plumbing.invalid")
    await queue_outreach(session, old, dry)
    await session.commit()
    await send_due(session, dry, now=LIVE_NOW)
    rerun = await seed_lead(session, i=2, email="owner@rerun-plumbing.invalid")
    message = await queue_outreach(session, rerun, live_settings(settings))
    assert not message.dry_run


async def test_suppressed_lead_is_not_queued(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead = await seed_lead(session, i=1, email="owner@supp-one.invalid")
    assert await suppress(session, SuppressionKind.EMAIL, "OWNER@supp-one.invalid", "fixture")
    assert not await suppress(session, SuppressionKind.EMAIL, "owner@supp-one.invalid", "again")  # idempotent
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, lead, s)
    assert err.value.reason == "suppressed"
    assert lead.state == LeadState.DISQUALIFIED and lead.reason_code == ReasonCode.SUPPRESSED

    by_domain = await seed_lead(session, i=2, email="office@supp-two.invalid")
    await suppress(session, SuppressionKind.DOMAIN, "www.supp-two.invalid", "fixture")
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, by_domain, s)
    assert err.value.reason == "suppressed_domain"  # a domain-only match holds the lead for review
    assert by_domain.state == LeadState.ENRICHED


async def test_suppression_after_queueing_cancels_the_send(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead = await seed_lead(session)
    message = await queue_outreach(session, lead, s)
    await session.commit()
    await suppress(session, SuppressionKind.LEAD, lead.id, "fixture")
    await session.commit()
    report = await send_due(session, s, now=LIVE_NOW)
    assert (report.cancelled, report.sent_dry_run) == (1, 0)
    assert (await _fresh(session, message)).status == OutreachStatus.CANCELLED
    fresh = await _lead(session, lead)
    assert fresh.state == LeadState.DISQUALIFIED and fresh.reason_code == ReasonCode.SUPPRESSED


# --- live sends ----------------------------------------------------------------------------------------------

async def test_live_send_over_an_http_email_provider(session: AsyncSession, settings: Settings,
                                                      deliverable: None) -> None:
    s = live_settings(settings)
    lead = await seed_lead(session)
    message = await queue_outreach(session, lead, s)
    assert message.status == OutreachStatus.APPROVED and not message.dry_run
    await session.commit()
    recorder = Recorder(lambda request: httpx.Response(200, json={"id": "re-fixture-1"}))
    report = await send_due(session, s, channel=HttpEmailStandIn("re_fixture_key", http=recorder.client()),
                            now=LIVE_NOW)
    assert report.sent == 1 and report.problems == []
    (request,) = recorder.requests
    assert str(request.url) == "https://api.resend.com/emails"
    assert request.headers["Authorization"] == "Bearer re_fixture_key"
    assert request.headers["Idempotency-Key"] == message.idempotency_key
    body = json_body(request)
    assert body["to"] == [message.to_address] and body["subject"] == message.subject
    assert body["text"] == message.body
    assert body["from"] == "Alex Fixture <hello@studio.example.com>" and body["reply_to"] == "hello@studio.example.com"
    assert body["headers"]["List-Unsubscribe"].startswith("<https://app.example.com/u/")
    assert "mailto:hello@studio.example.com?subject=unsubscribe" in body["headers"]["List-Unsubscribe"]
    assert body["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    sent = await _fresh(session, message)
    assert (sent.status, sent.provider, sent.provider_message_id, sent.dry_run) == (
        OutreachStatus.SENT, "resend", "re-fixture-1", False)
    fresh = await _lead(session, lead)
    assert fresh.state == LeadState.PITCHED and fresh.reason_code == ReasonCode.SENT


async def test_resend_never_carries_a_pitch(session: AsyncSession, settings: Settings, deliverable: None) -> None:
    """Regression: with RESEND_API_KEY set, live pitches went out through Resend, whose Acceptable Use Policy prohibits
    cold outreach (https://resend.com/legal/acceptable-use). The pitch now waits, approved, for an SMTP mailbox."""
    s = live_settings(settings)
    lead = await seed_lead(session)
    message = await queue_outreach(session, lead, s)
    await session.commit()
    recorder = Recorder(lambda request: httpx.Response(200, json={"id": "re-fixture-1"}))
    report = await send_due(session, s, channel=ResendChannel("re_fixture_key", http=recorder.client()), now=LIVE_NOW)
    assert recorder.requests == [] and report.sent == 0 and report.deferred == 1
    assert any("does not allow cold outreach" in problem for problem in report.problems)
    held = await _fresh(session, message)
    assert held.status == OutreachStatus.APPROVED and held.sent_at is None and held.error is None


async def test_resend_still_sends_the_welcome_email(session: AsyncSession, settings: Settings,
                                                    deliverable: None) -> None:
    """A paying customer's welcome email is transactional, so Resend may carry it."""
    s = live_settings(settings, require_approval=False)
    campaign = make_campaign(dry_run=False)
    session.add(campaign)
    lead = await seed_lead(session, campaign=campaign)
    await queue_outreach(session, lead, s)
    paid = await apply_payment_event(session, {
        "id": "evt_fixture_paid", "type": "checkout.session.completed", "livemode": True,
        "data": {"object": {"id": "cs_live_fixture", "client_reference_id": lead.slug, "payment_status": "paid",
                            "amount_total": 49900, "currency": "usd", "metadata": {"offer": "starter"}}}}, s)
    assert paid.status == "paid"
    await session.commit()
    recorder = Recorder(lambda request: httpx.Response(200, json={"id": "re-welcome-1"}))
    report = await send_due(session, s, channel=ResendChannel("re_fixture_key", http=recorder.client()), now=LIVE_NOW)
    assert report.sent == 1 and len(recorder.requests) == 1
    assert json_body(recorder.requests[0])["subject"] == "Your new website: next steps"


def test_only_smtp_may_carry_pitches(settings: Settings) -> None:
    both = build_channels(live_settings(settings, resend_api_key="re_fixture", smtp_host="smtp.example.com"))
    assert both[Channel.EMAIL].provider == "smtp" and both[Channel.EMAIL].cold_outreach
    resend_only = build_channels(live_settings(settings, resend_api_key="re_fixture", smtp_host=None))
    assert resend_only[Channel.EMAIL].provider == "resend" and not resend_only[Channel.EMAIL].cold_outreach


async def test_live_run_level_gates(session: AsyncSession, settings: Settings, deliverable: None) -> None:
    s = live_settings(settings)
    message = await queue_outreach(session, await seed_lead(session), s)
    await session.commit()
    refusing = HttpEmailStandIn("re_fixture_key", http=Recorder(refuse).client())

    missing = await send_due(session, live_settings(settings, operator_postal_address=None), channel=refusing,
                             now=LIVE_NOW)
    assert missing.problems == ["OPERATOR_POSTAL_ADDRESS missing"] and missing.sent == 0
    weekend = await send_due(session, s, channel=refusing, now=WEEKEND)
    assert weekend.sent == 0 and "send window" in weekend.problems[0]
    assert (await _fresh(session, message)).status == OutreachStatus.APPROVED  # held, not blocked


async def test_live_message_gates_block(session: AsyncSession, settings: Settings) -> None:
    s = live_settings(settings)
    refusing = HttpEmailStandIn("re_fixture_key", http=Recorder(refuse).client())
    reserved = await queue_outreach(session, await seed_lead(session, i=1), s)  # a .invalid address
    await session.commit()
    report = await send_due(session, s, channel=refusing, now=LIVE_NOW)
    assert report.blocked == 1
    blocked = await _fresh(session, reserved)
    assert blocked.status == OutreachStatus.BLOCKED and "reserved or fictional" in (blocked.error or "")
    assert "invalid" not in (blocked.error or "")  # errors never carry the address


async def test_live_blocks_unsigned_links_and_local_urls(session: AsyncSession, settings: Settings,
                                                         deliverable: None) -> None:
    unsigned = dry_settings(settings, reply_webhook_secret=None)
    message = await queue_outreach(session, await seed_lead(session, i=1), unsigned)
    assert "/u/unsigned." in message.body
    await session.commit()
    refusing = HttpEmailStandIn("re_fixture_key", http=Recorder(refuse).client())
    await send_due(session, live_settings(settings, public_base_url="http://localhost:8000"), channel=refusing,
                   now=LIVE_NOW)
    blocked = await _fresh(session, message)
    assert blocked.status == OutreachStatus.BLOCKED
    assert "unsubscribe link" in (blocked.error or "") and "PUBLIC_BASE_URL" in (blocked.error or "")

    # Once configured, the blocked message is re-rendered in place (same id and idempotency key) and sent.
    s = live_settings(settings)
    fixed = await rerender(session, message.id, s)
    assert fixed.id == message.id and fixed.status == OutreachStatus.APPROVED and fixed.error is None
    assert body_link_valid(fixed.body, fixed.id, s) and not fixed.dry_run
    await session.commit()
    recorder = Recorder(lambda request: httpx.Response(200, json={"id": "re-fixture-2"}))
    report = await send_due(session, s, channel=HttpEmailStandIn("k", http=recorder.client()), now=LIVE_NOW)
    assert report.sent == 1
    with pytest.raises(OutreachNotEligible) as err:
        await rerender(session, message.id, s)
    assert err.value.reason == "not_pending"


async def test_dry_run_approval_is_renewed_before_live(session: AsyncSession, settings: Settings,
                                                       deliverable: None) -> None:
    message = await queue_outreach(session, await seed_lead(session), dry_settings(settings))
    assert message.status == OutreachStatus.APPROVED and message.dry_run  # auto-approved in DRY_RUN
    await session.commit()
    live = live_settings(settings, require_approval=True)
    recorder = Recorder(lambda request: httpx.Response(200, json={"id": "re-fixture-3"}))
    channel = HttpEmailStandIn("k", http=recorder.client())
    report = await send_due(session, live, channel=channel, now=LIVE_NOW)
    assert (report.needs_approval, report.sent, recorder.requests) == (1, 0, [])
    held = await _fresh(session, message)
    assert held.status == OutreachStatus.QUEUED and not held.dry_run
    rendered = await rerender(session, message.id, live)  # live identity and public links
    assert rendered.status == OutreachStatus.QUEUED
    assert await approve(session, [message.id]) == 1
    await session.commit()
    report = await send_due(session, live, channel=channel, now=LIVE_NOW)
    assert report.sent == 1 and len(recorder.requests) == 1


async def test_provider_errors(session: AsyncSession, settings: Settings, deliverable: None) -> None:
    s = live_settings(settings)
    first = await queue_outreach(session, await seed_lead(session, i=1), s)
    second = await queue_outreach(session, await seed_lead(session, i=2), s)
    await session.commit()
    down = Recorder(lambda request: httpx.Response(503, json={"name": "internal_server_error"}))
    report = await send_due(session, s, channel=HttpEmailStandIn("k", http=down.client()), now=LIVE_NOW)
    assert (report.sent, report.deferred, len(down.requests)) == (0, 2, 1)  # stops after a transient error
    held = await _fresh(session, first)
    assert held.status == OutreachStatus.APPROVED and held.sent_at is None
    assert held.error == "resend HTTP 503 (internal_server_error)"

    rejected = Recorder(lambda request: httpx.Response(422, json={"name": "validation_error", "message": "x"}))
    report = await send_due(session, s, channel=HttpEmailStandIn("k", http=rejected.client()), now=LIVE_NOW)
    assert report.failed == 2
    failed = await _fresh(session, second)
    assert failed.status == OutreachStatus.FAILED and failed.error == "resend HTTP 422 (validation_error)"


# --- SMS consent ---------------------------------------------------------------------------------------------

async def test_sms_requires_consent(session: AsyncSession, settings: Settings, deliverable: None) -> None:
    s = live_settings(settings, twilio_account_sid=TWILIO_SID, twilio_auth_token="fixture-token",
                      twilio_from_number="+16145550100")
    lead = await seed_lead(session, email=None, phone="(614) 555-0177")
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, lead, s)
    assert err.value.reason == "no_channel"
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, lead, s, channel=Channel.SMS)
    assert err.value.reason == "sms_consent_required"

    await record_sms_consent(session, lead, source="operator")
    message = await queue_outreach(session, lead, s)
    assert message.channel == Channel.SMS and message.to_address == "+16145550177"
    assert "Reply STOP to opt out" in message.body and message.subject is None
    await session.commit()

    recorder = Recorder(lambda request: httpx.Response(201, json={"sid": "SM" + "a" * 32, "status": "queued"}))
    twilio = TwilioSmsChannel(TWILIO_SID, "fixture-token", "+16145550100", http=recorder.client())
    report = await send_due(session, s, channel=twilio, now=LIVE_NOW)
    assert report.sent == 1
    (request,) = recorder.requests
    assert str(request.url) == f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_SID}/Messages.json"
    form = parse_qs(request.content.decode())
    assert form["To"] == ["+16145550177"] and form["From"] == ["+16145550100"] and form["Body"] == [message.body]
    expected = base64.b64encode(f"{TWILIO_SID}:fixture-token".encode()).decode()
    assert request.headers["Authorization"] == f"Basic {expected}"


async def test_sms_without_consent_is_blocked_even_in_dry_run(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead = await seed_lead(session, email=None, phone="(614) 555-0178", state=LeadState.OUTREACH_QUEUED)
    session.add(OutreachMessage(lead_id=lead.id, campaign_id=lead.campaign_id, channel=Channel.SMS,
                                to_address="+16145550178", body="Hi. Reply STOP to opt out.", touch=1,
                                status=OutreachStatus.APPROVED, idempotency_key=f"fixture:{lead.id}"))
    await session.commit()
    dry = DryRunChannel()
    report = await send_due(session, s, channel=dry, now=LIVE_NOW)
    assert report.blocked == 1 and dry.sent == []
    with pytest.raises(ConfigError):
        TwilioSmsChannel("not-a-sid", "t", "+16145550100")


# --- unsubscribe links ---------------------------------------------------------------------------------------

async def test_unsubscribe_link_suppresses_and_is_idempotent(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead = await seed_lead(session, name="Unsub Plumbing", email="owner@unsub-plumbing.invalid")
    message = await queue_outreach(session, lead, s)
    await session.commit()
    await send_due(session, s, now=LIVE_NOW)
    match = LINK_TOKEN.search(message.body)
    assert match is not None
    result = await unsubscribe(session, match["token"], s)
    await session.commit()
    assert result.status == "unsubscribed" and result.lead_id == lead.id
    fresh = await _lead(session, lead)
    assert fresh.state == LeadState.DISQUALIFIED and fresh.reason_code == ReasonCode.OPTED_OUT
    rows = {(r.kind, r.value) for r in await session.scalars(select(Suppression))}
    assert rows == {(SuppressionKind.LEAD, lead.id), (SuppressionKind.EMAIL, "owner@unsub-plumbing.invalid"),
                    (SuppressionKind.DOMAIN, "unsub-plumbing.invalid")}
    assert (await unsubscribe(session, match["token"], s)).status == "already"
    assert (await unsubscribe(session, "nope", s)).status == "invalid"
    assert (await unsubscribe(session, make_unsubscribe_token(new_id(), s), s)).status == "invalid"
    events = await session.scalar(select(func.count()).select_from(ConversionEvent).where(
        ConversionEvent.kind == ConversionKind.OPT_OUT))
    assert events == 1


# --- follow-ups ----------------------------------------------------------------------------------------------

async def test_followups(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    quiet = await seed_lead(session, i=1)
    replied = await seed_lead(session, i=2)
    suppressed = await seed_lead(session, i=3)
    for lead in (quiet, replied, suppressed):
        await queue_outreach(session, lead, s)
    await session.commit()
    assert (await send_due(session, s, now=LIVE_NOW)).sent_dry_run == 3

    assert await schedule_followups(session, s, now=LIVE_NOW + timedelta(days=3)) == []
    session.add(ConversionEvent(lead_id=replied.id, campaign_id=replied.campaign_id, kind=ConversionKind.REPLY,
                                source="fixture", external_id="fixture-reply", intent="OTHER"))
    await suppress(session, SuppressionKind.LEAD, suppressed.id, "fixture")
    created = await schedule_followups(session, s, now=LIVE_NOW + timedelta(days=4))
    assert [m.lead_id for m in created] == [quiet.id]
    follow_up = created[0]
    assert follow_up.touch == 2 and follow_up.subject == "Following up: website preview for Example Plumbing 1"
    assert body_link_valid(follow_up.body, follow_up.id, s)
    assert await schedule_followups(session, s, now=LIVE_NOW + timedelta(days=4)) == []
    await session.commit()

    report = await send_due(session, s, now=LIVE_NOW + timedelta(days=4))
    assert report.sent_dry_run == 1
    fresh = await _lead(session, quiet)
    assert fresh.state == LeadState.PITCHED and fresh.reason_code == ReasonCode.FOLLOW_UP
    assert await schedule_followups(session, s, now=LIVE_NOW + timedelta(days=30)) == []  # two touches max


async def test_followup_cancelled_when_a_reply_arrives_first(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead = await seed_lead(session)
    await queue_outreach(session, lead, s)
    await session.commit()
    await send_due(session, s, now=LIVE_NOW)
    (follow_up,) = await schedule_followups(session, s, now=LIVE_NOW + timedelta(days=5))
    session.add(ConversionEvent(lead_id=lead.id, campaign_id=lead.campaign_id, kind=ConversionKind.REPLY,
                                source="fixture", external_id="fixture-reply-2", intent="QUESTIONS"))
    await session.commit()
    report = await send_due(session, s, now=LIVE_NOW + timedelta(days=5))
    assert report.cancelled == 1 and report.sent_dry_run == 0
    assert (await _fresh(session, follow_up)).status == OutreachStatus.CANCELLED


# --- concurrency ---------------------------------------------------------------------------------------------

async def test_concurrent_send_runs_send_each_message_once(session_factory: async_sessionmaker[AsyncSession],
                                                           settings: Settings) -> None:
    s = dry_settings(settings)
    async with session_factory() as setup:
        for i in range(1, 5):
            await queue_outreach(setup, await seed_lead(setup, i=i), s)
        await setup.commit()
    dry = DryRunChannel()

    async def run() -> int:
        async with session_factory() as worker:
            return (await send_due(worker, s, channel=dry, now=LIVE_NOW)).sent_dry_run

    counts = await asyncio.gather(run(), run())
    assert sum(counts) == 4
    assert len(dry.sent) == 4 and len({m.message_id for m in dry.sent}) == 4
    async with session_factory() as check:
        moves = await check.scalar(select(func.count()).select_from(LeadTransition).where(
            LeadTransition.to_state == LeadState.PITCHED))
        assert moves == 4


# --- SMTP adapter --------------------------------------------------------------------------------------------

class FakeSMTP:
    instances: list[FakeSMTP] = []

    def __init__(self, host: str, port: int, timeout: float, context: ssl.SSLContext,
                 starttls_error: Exception | None = None) -> None:
        self.host, self.port, self.context = host, port, context
        self.calls: list[Any] = []
        self.sent: Any = None
        self._starttls_error = starttls_error
        FakeSMTP.instances.append(self)

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append("quit")

    def starttls(self, context: ssl.SSLContext | None = None) -> None:
        if self._starttls_error is not None:
            raise self._starttls_error
        self.calls.append(("starttls", context))

    def login(self, user: str, password: str) -> None:
        self.calls.append(("login", user))

    def send_message(self, msg: Any) -> None:
        self.sent = msg


def _factory(error: Exception | None = None) -> Any:
    def make(host: str, port: int, timeout: float, context: ssl.SSLContext) -> smtplib.SMTP:
        return cast(smtplib.SMTP, FakeSMTP(host, port, timeout, context, error))
    return make


def _outbound(**over: Any) -> OutboundMessage:
    values: dict[str, Any] = {
        "message_id": "0" * 32, "channel": Channel.EMAIL, "to": "owner@example-plumbing.invalid",
        "subject": "A free website preview", "body": "Hello", "from_email": "hello@studio.example.com",
        "from_name": "Alex Fixture", "reply_to": "hello@studio.example.com",
        "headers": {"List-Unsubscribe": "<https://app.example.com/u/x>"},
    }
    values.update(over)
    return OutboundMessage(**values)


async def test_smtp_uses_verified_starttls() -> None:
    channel = SmtpChannel("smtp.example.com", 587, "user", "fixture-password", smtp_factory=_factory())
    result = await channel.send(_outbound())
    fake = FakeSMTP.instances[-1]
    kind, context = fake.calls[0]
    assert kind == "starttls" and isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert ("login", "user") in fake.calls
    assert fake.sent["Message-ID"] == f"<{'0' * 32}@studio.example.com>" == result.provider_message_id
    assert fake.sent["List-Unsubscribe"] == "<https://app.example.com/u/x>"
    assert fake.sent["From"] == "Alex Fixture <hello@studio.example.com>"


async def test_smtp_failures_and_implicit_tls() -> None:
    no_tls = SmtpChannel("smtp.example.com", 587, smtp_factory=_factory(smtplib.SMTPNotSupportedError("no")))
    with pytest.raises(ChannelError) as err:
        await no_tls.send(_outbound())
    assert not err.value.transient
    flaky = SmtpChannel("smtp.example.com", 587, smtp_factory=_factory(smtplib.SMTPServerDisconnected("gone")))
    with pytest.raises(ChannelError) as err:
        await flaky.send(_outbound())
    assert err.value.transient
    implicit = SmtpChannel("smtp.example.com", 465, smtp_factory=_factory())
    await implicit.send(_outbound())
    assert not any(isinstance(c, tuple) and c[0] == "starttls" for c in FakeSMTP.instances[-1].calls)
    with pytest.raises(ChannelError):
        await implicit.send(_outbound(subject="Hi\r\nBcc: someone@example.invalid"))


@pytest.mark.parametrize(("over", "why"), [
    ({"country": "CA", "region": "ON"}, "outside the US (CA)"),
    ({"country": "GB", "region": "England"}, "outside the US (GB)"),
    ({"country": None, "region": "Bavaria"}, "could not be confirmed as US"),
    ({"country": None, "region": None}, "could not be confirmed as US"),
])
async def test_businesses_outside_the_us_are_never_pitched(session: AsyncSession, settings: Settings,
                                                           over: dict[str, Any], why: str) -> None:
    """Regression: the country was stored but never checked, so a campaign geocoded to Toronto or London would cold
    email businesses where that needs prior consent (CASL, PECR/GDPR)."""
    lead = await seed_lead(session, **over)
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, lead, dry_settings(settings))
    assert err.value.reason == "jurisdiction" and why in str(err.value)


@pytest.mark.parametrize("over", [{"country": "US", "region": "Texas"}, {"country": None, "region": "TX"},
                                  {"country": "usa", "region": None}])
async def test_us_businesses_pass_the_jurisdiction_gate(session: AsyncSession, settings: Settings,
                                                        over: dict[str, Any]) -> None:
    lead = await seed_lead(session, **over)
    assert await queue_outreach(session, lead, dry_settings(settings)) is not None


async def test_live_send_rechecks_the_jurisdiction(session: AsyncSession, settings: Settings,
                                                   deliverable: None) -> None:
    """A pitch queued before the business's country was corrected (or merged in) is blocked at send time."""
    s = live_settings(settings)
    lead = await seed_lead(session)
    message = await queue_outreach(session, lead, s)
    await approve(session, [message.id])
    lead.country = "CA"
    await session.commit()
    refusing = HttpEmailStandIn("re_fixture_key", http=Recorder(refuse).client())
    report = await send_due(session, s, channel=refusing, now=LIVE_NOW)
    assert report.blocked == 1 and report.sent == 0
    assert "outside the US (CA)" in ((await _fresh(session, message)).error or "")


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_twilio_gateway_error_is_never_resent(session: AsyncSession, settings: Settings, deliverable: None,
                                                     status: int) -> None:
    """Regression: a Twilio 5xx was retried, but the message may already exist and Twilio takes no idempotency key,
    so the business could get the same text twice. It now waits for the operator's check (delivery unknown)."""
    s = live_settings(settings, twilio_account_sid=TWILIO_SID, twilio_auth_token="fixture-token",
                      twilio_from_number="+16145550100")
    lead = await seed_lead(session, email=None, phone="(614) 555-0177")
    await record_sms_consent(session, lead, source="operator")
    message = await queue_outreach(session, lead, s)
    await session.commit()
    recorder = Recorder(lambda request: httpx.Response(status, json={"code": 20500}))
    twilio = TwilioSmsChannel(TWILIO_SID, "fixture-token", "+16145550100", http=recorder.client())
    await send_due(session, s, channel=twilio, now=LIVE_NOW)
    await send_due(session, s, channel=twilio, now=LIVE_NOW + timedelta(hours=1))
    assert len(recorder.requests) == 1  # one POST, never repeated
    fresh = await _fresh(session, message)
    # FAILED with the "delivery unknown" prefix: the Messages page asks the operator whether it arrived.
    assert fresh.status == OutreachStatus.FAILED and (fresh.error or "").startswith("delivery unknown")


async def test_twilio_rate_limit_is_retried(session: AsyncSession, settings: Settings, deliverable: None) -> None:
    """A 429 means Twilio refused the request, so a retry cannot duplicate the text."""
    try:
        await TwilioSmsChannel(TWILIO_SID, "t", "+16145550100", http=Recorder(
            lambda request: httpx.Response(429, json={"code": 20429})).client()).send(
            OutboundMessage(message_id="m", channel=Channel.SMS, to="+16145550177", body="hi"))
    except ChannelError as exc:
        assert exc.transient and not exc.delivery_unknown
    else:
        raise AssertionError("a 429 must raise")


async def test_dispatch_holds_approved_pitch_if_release_evidence_expires(
        session: AsyncSession, settings: Settings, deliverable: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from wse.app import release_gates

    s = live_settings(settings)
    message = await queue_outreach(session, await seed_lead(session), s)
    await session.commit()

    async def expired(*args: object, **kwargs: object) -> list[str]:
        return ["lead accuracy evidence expired"]

    monkeypatch.setattr(release_gates, "evidence_blockers", expired)
    recorder = Recorder(refuse)
    report = await send_due(session, s, channel=HttpEmailStandIn("re_fixture_key", http=recorder.client()),
                            now=LIVE_NOW)
    assert report.sent == 0 and report.deferred == 1 and recorder.requests == []
    assert "lead accuracy evidence expired" in report.problems
    held = await _fresh(session, message)
    assert held.status == OutreachStatus.APPROVED and held.sent_at is None
