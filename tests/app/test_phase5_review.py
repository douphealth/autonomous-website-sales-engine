"""Phase 5 review regressions: junk contact addresses, the daily cap under concurrent runs, ambiguous provider
failures, the "no website" claim, Hunter domains, opt-out false positives, ISP mailbox domains, bounce
detection, pitch wording and live link checks. Offline and synthetic only: MockTransport providers, fake SMTP
objects, fictional businesses and 555-01xx numbers; real mailbox-provider domains appear only with fictional
``fixture-`` mailboxes in dry-run flows that never leave the machine."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import smtplib
import ssl
from datetime import timedelta
from typing import Any, cast

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from wse.app.enrich import HunterClient, enrich_lead, hunter_domain, lead_domain
from wse.app.models import (
    BusinessLead,
    Channel,
    OutreachMessage,
    OutreachStatus,
    Suppression,
    SuppressionKind,
    WebsiteStatus,
)
from wse.app.outreach import (
    ChannelError,
    DryRunChannel,
    OutboundMessage,
    OutreachNotEligible,
    ReplyIntent,
    SmtpChannel,
    TwilioSmsChannel,
    guards,
    handle_reply,
    queue_outreach,
    record_sms_consent,
    schedule_followups,
    send_due,
    sign_generic,
    suppress,
)
from wse.app.outreach.intent import classify_reply_detailed, classify_reply_rules, opt_out_signal
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode

from .test_phase5_support import (
    INDEPENDENT_SEARCH,
    LIVE_NOW,
    REPLY_SECRET,
    HttpEmailStandIn,
    Recorder,
    dry_settings,
    live_settings,
    refuse,
    seed_lead,
)

#: These call paid providers directly, so they need the spend scope production code always opens.
pytestmark = pytest.mark.usefixtures("paid_scope")

TWILIO_SID = "AC" + "2" * 32


@pytest.fixture
def deliverable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let reserved fixture addresses pass the live deliverability gate (the transport is mocked anyway)."""
    monkeypatch.setattr(guards, "is_reserved_destination", lambda address, channel: False)


async def _fresh(session: AsyncSession, message_id: str) -> OutreachMessage:
    found = await session.get(OutreachMessage, message_id, populate_existing=True)
    assert found is not None
    return found


async def _lead(session: AsyncSession, lead_id: str) -> BusinessLead:
    found = await session.get(BusinessLead, lead_id, populate_existing=True)
    assert found is not None
    return found


async def _suppressions(session: AsyncSession) -> set[tuple[SuppressionKind, str]]:
    return {(row.kind, row.value) for row in await session.scalars(select(Suppression))}


# --- 1. junk addresses are never used --------------------------------------------------------------------------

@pytest.mark.parametrize("junk", ["noreply@plumbing-co.invalid", "info@yelp.com", "logo@2x.png",
                                  "sentry@wixpress.com"])
async def test_enrichment_clears_a_junk_lead_email(session: AsyncSession, settings: Settings, junk: str) -> None:
    lead = await seed_lead(session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK, email=junk)
    result = await enrich_lead(session, lead, settings)
    assert result.reason == ReasonCode.CONTACT_FOUND and result.email is None and result.phone
    assert lead.email is None  # the junk value no longer sits in the contact column
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, lead, dry_settings(settings))
    assert err.value.reason == "no_channel"  # a phone alone needs SMS consent


async def test_queue_ignores_a_junk_email_set_after_enrichment(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session, email="logo@2x.png")  # ENRICHED with a junk value (stale or hand-edited)
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, lead, dry_settings(settings))
    assert err.value.reason == "no_channel"
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, lead, dry_settings(settings), channel=Channel.EMAIL)
    assert err.value.reason == "no_address"


async def test_live_gate_rechecks_the_destination_address(session: AsyncSession, settings: Settings,
                                                          deliverable: None) -> None:
    s = live_settings(settings)
    lead = await seed_lead(session)
    message = await queue_outreach(session, lead, s)
    message.to_address = "sentry@wixpress.com"  # as if written by an older version
    await session.commit()
    recorder = Recorder(refuse)
    report = await send_due(session, s, channel=HttpEmailStandIn("k", http=recorder.client()), now=LIVE_NOW)
    assert (report.sent, report.blocked, recorder.requests) == (0, 1, [])
    blocked = await _fresh(session, message.id)
    assert blocked.status == OutreachStatus.BLOCKED and "not a usable contact address" in (blocked.error or "")


# --- 2. the daily cap holds across concurrent runs -------------------------------------------------------------

class SlowDryRun(DryRunChannel):
    async def send(self, message: OutboundMessage) -> Any:
        await asyncio.sleep(0.01)  # let the other runs interleave between claim and record
        return await super().send(message)


async def test_concurrent_runs_respect_the_warmup_cap(session_factory: async_sessionmaker[AsyncSession],
                                                      settings: Settings) -> None:
    s = dry_settings(settings, daily_send_cap=25)  # warm-up day 0: 5 sends
    async with session_factory() as setup:
        for i in range(1, 13):
            await queue_outreach(setup, await seed_lead(setup, i=i), s)
        await setup.commit()
    channel = SlowDryRun()

    async def run() -> int:
        async with session_factory() as worker:
            return (await send_due(worker, s, channel=channel, now=LIVE_NOW)).sent_dry_run

    counts = await asyncio.gather(run(), run(), run())
    assert sum(counts) == 5 and len(channel.sent) == 5
    async with session_factory() as check:
        sent = await check.scalar(select(func.count()).select_from(OutreachMessage).where(
            OutreachMessage.status == OutreachStatus.SENT_DRY_RUN))
        assert sent == 5
        report = await send_due(check, s, channel=channel, now=LIVE_NOW + timedelta(hours=1))
        assert (report.sent_today_before, report.sent_dry_run, report.deferred) == (5, 0, 7)


async def test_in_flight_claims_count_toward_the_cap(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings, daily_send_cap=2)
    first = await queue_outreach(session, await seed_lead(session, i=1), s)
    await queue_outreach(session, await seed_lead(session, i=2), s)
    await queue_outreach(session, await seed_lead(session, i=3), s)
    first.sent_at = LIVE_NOW  # claimed by another worker, provider call still in flight
    await session.commit()
    report = await send_due(session, s, now=LIVE_NOW)
    assert (report.sent_today_before, report.sent_dry_run, report.deferred) == (1, 1, 1)


# --- 3. ambiguous provider failures are never retried ----------------------------------------------------------

async def test_timeout_after_the_request_is_not_retried(session: AsyncSession, settings: Settings,
                                                        deliverable: None) -> None:
    s = live_settings(settings, twilio_account_sid=TWILIO_SID, twilio_auth_token="fixture-token",
                      twilio_from_number="+16145550100")
    lead = await seed_lead(session, email=None, phone="(614) 555-0177")
    await record_sms_consent(session, lead, source="operator")
    message = await queue_outreach(session, lead, s)
    await session.commit()

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("fixture", request=request)

    recorder = Recorder(timeout)
    twilio = TwilioSmsChannel(TWILIO_SID, "fixture-token", "+16145550100", http=recorder.client())
    first = await send_due(session, s, channel=twilio, now=LIVE_NOW)
    assert (first.sent, first.delivery_unknown, len(recorder.requests)) == (0, 1, 1)
    unknown = await _fresh(session, message.id)
    assert unknown.status == OutreachStatus.FAILED and (unknown.error or "").startswith("delivery unknown")
    assert unknown.sent_at is not None
    second = await send_due(session, s, channel=twilio, now=LIVE_NOW + timedelta(minutes=5))
    assert second.sent == 0 and len(recorder.requests) == 1  # never POSTed twice


async def test_connect_errors_stay_retryable(session: AsyncSession, settings: Settings, deliverable: None) -> None:
    s = live_settings(settings)
    message = await queue_outreach(session, await seed_lead(session), s)
    await session.commit()
    calls: list[int] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("fixture", request=request)
        return httpx.Response(200, json={"id": "re-fixture-9"})

    channel = HttpEmailStandIn("k", http=Recorder(flaky).client())
    first = await send_due(session, s, channel=channel, now=LIVE_NOW)
    assert (first.sent, first.deferred) == (0, 1)
    held = await _fresh(session, message.id)
    assert held.status == OutreachStatus.APPROVED and held.sent_at is None
    second = await send_due(session, s, channel=channel, now=LIVE_NOW + timedelta(minutes=5))
    assert second.sent == 1 and len(calls) == 2


class _SmtpFake:
    def __init__(self, *, connect_error: Exception | None = None, send_error: Exception | None = None,
                 quit_error: Exception | None = None) -> None:
        self.connect_error, self.send_error, self.quit_error = connect_error, send_error, quit_error
        self.sent: list[Any] = []

    def factory(self, host: str, port: int, timeout: float, context: ssl.SSLContext) -> smtplib.SMTP:
        if self.connect_error is not None:
            raise self.connect_error
        return cast(smtplib.SMTP, self)

    def __enter__(self) -> _SmtpFake:
        return self

    def __exit__(self, *exc: object) -> None:
        if self.quit_error is not None:
            raise self.quit_error

    def starttls(self, context: ssl.SSLContext | None = None) -> None:
        return None

    def send_message(self, msg: Any) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(msg)


def _outbound() -> OutboundMessage:
    return OutboundMessage(message_id="0" * 32, channel=Channel.EMAIL, to="owner@example-plumbing.invalid",
                           subject="A free website preview", body="Hello", from_email="hello@studio.example.com")


@pytest.mark.parametrize(("fake", "transient", "unknown"), [
    (_SmtpFake(connect_error=ConnectionRefusedError("fixture")), True, False),
    (_SmtpFake(connect_error=TimeoutError("fixture")), True, False),
    (_SmtpFake(send_error=smtplib.SMTPServerDisconnected("fixture")), False, True),
    (_SmtpFake(send_error=TimeoutError("fixture")), False, True),
    (_SmtpFake(send_error=smtplib.SMTPDataError(451, b"try later")), True, False),
    (_SmtpFake(send_error=smtplib.SMTPDataError(554, b"rejected")), False, False),
])
async def test_smtp_failure_phases(fake: _SmtpFake, transient: bool, unknown: bool) -> None:
    with pytest.raises(ChannelError) as err:
        await SmtpChannel("smtp.example.com", 587, smtp_factory=fake.factory).send(_outbound())
    assert (err.value.transient, err.value.delivery_unknown) == (transient, unknown)


async def test_smtp_quit_failure_after_acceptance_is_a_success() -> None:
    fake = _SmtpFake(quit_error=smtplib.SMTPServerDisconnected("fixture"))
    result = await SmtpChannel("smtp.example.com", 587, smtp_factory=fake.factory).send(_outbound())
    assert result.provider == "smtp" and len(fake.sent) == 1


# --- 4. the "no website" claim needs a definitive latest search -----------------------------------------------

def _run(run_id: str, attempt: int, row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "detail": {**row.get("detail", {}), "run_id": run_id, "attempt": attempt, "version": "fixture"}}


SEARCH_OK = {"kind": "search_query", "source": "serper", "outcome": "ok", "subject": "web", "detail": {"hits": []}}


@pytest.mark.parametrize("probe", ["ambiguous", "unverifiable", "transient", "first_party"])
async def test_no_site_claim_vetoed_by_inconclusive_probes(session: AsyncSession, settings: Settings,
                                                          probe: str) -> None:
    lead = await seed_lead(session, evidence=[
        _run("r1", 1, SEARCH_OK),
        _run("r1", 1, {"kind": "search_site", "source": "http", "outcome": "unrelated"}),
        _run("r1", 1, {"kind": "search_site", "source": "http", "outcome": probe})])
    message = await queue_outreach(session, lead, dry_settings(settings))
    assert message.variant == "neutral" and "couldn't find" not in message.body


async def test_no_site_claim_with_definitive_negatives(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session, evidence=[
        _run("r1", 1, {"kind": "listed_website", "source": "http", "outcome": "empty"}),
        _run("r1", 1, {"kind": "candidate_site", "source": "http", "outcome": "parked"}),
        _run("r1", 1, SEARCH_OK),
        _run("r1", 1, {"kind": "search_site", "source": "http", "outcome": "directory"}),
        _run("r1", 1, {"kind": "search_site", "source": "http", "outcome": "unrelated"})])
    assert (await queue_outreach(session, lead, dry_settings(settings))).variant == "no_site_verified"


async def test_no_site_claim_uses_the_latest_run_only(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    stale = await seed_lead(session, i=1, evidence=[
        _run("old", 1, SEARCH_OK),
        _run("new", 2, {**SEARCH_OK, "outcome": "transient"})])
    assert (await queue_outreach(session, stale, s)).variant == "neutral"
    partial = await seed_lead(session, i=2, evidence=[
        _run("r1", 1, SEARCH_OK), _run("r1", 1, {**SEARCH_OK, "subject": "maps", "outcome": "error"})])
    assert (await queue_outreach(session, partial, s)).variant == "neutral"
    fresh = await seed_lead(session, i=3, evidence=[
        _run("old", 1, {"kind": "search_site", "source": "http", "outcome": "ambiguous"}),
        _run("new", 2, SEARCH_OK)])
    assert (await queue_outreach(session, fresh, s)).variant == "no_site_verified"
    legacy = await seed_lead(session, i=4, evidence=[INDEPENDENT_SEARCH])  # rows without run fields
    assert (await queue_outreach(session, legacy, s)).variant == "no_site_verified"


# --- 5. Hunter only for the business's own registrable domain ---------------------------------------------------

@pytest.mark.parametrize("listed", [
    "https://joesplumbing.myshopify.com", "https://joes-plumbing.herokuapp.com", "http://joesplumbing.homestead.com",
    "https://acme-hvac.vercel.app", "https://dealers.carrier.com/joes-hvac", "https://joes.wixsite.com/plumbing",
    "https://myshopify.com",
])
def test_lead_domain_skips_platform_and_dealer_hosts(listed: str) -> None:
    lead = BusinessLead(name="Joe's Plumbing", listed_website=listed, website_status=WebsiteStatus.BROKEN_SITE)
    assert lead_domain(lead) is None and hunter_domain(lead) is None


def test_hunter_domain_needs_a_broken_or_parked_own_site() -> None:
    lead = BusinessLead(name="Acme Roofing", listed_website="https://www.acme-roofing.invalid/home",
                        website_status=WebsiteStatus.PARKED)
    assert lead_domain(lead) == hunter_domain(lead) == "acme-roofing.invalid"
    for status in (WebsiteStatus.NO_SITE, WebsiteStatus.UNRESOLVED, WebsiteStatus.UNKNOWN):
        lead.website_status = status
        assert hunter_domain(lead) is None


def _hunter(organization: str | None, *, webmail: bool = False) -> Recorder:
    return Recorder(lambda request: httpx.Response(200, json={"data": {
        "domain": request.url.params["domain"], "disposable": False, "webmail": webmail, "accept_all": False,
        "pattern": "{first}", "organization": organization, "linked_domains": [], "emails": [
            {"value": f"alex.smith@{request.url.params['domain']}", "type": "personal", "confidence": 95,
             "verification": {"status": "valid"}}]}, "meta": {"results": 1}}))


async def test_hunter_platform_listing_is_never_queried(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK, email=None,
                           phone=None, listed_website="https://joesplumbing.myshopify.com",
                           website_status=WebsiteStatus.BROKEN_SITE)
    result = await enrich_lead(session, lead, dry_settings(settings, hunter_api_key="k"),
                               hunter=HunterClient("k", http=Recorder(refuse).client()))
    assert not result.hunter_used and result.reason == ReasonCode.NO_CONTACT and lead.email is None


@pytest.mark.parametrize(("organization", "webmail", "accepted"), [
    ("Acme Roofing", False, True),
    (None, False, True),           # no organization: the domain itself carries the business name
    ("Shopify", False, False),     # someone else's organization
    ("Acme Roofing", True, False),  # a webmail domain is never the business's own
])
async def test_hunter_result_must_belong_to_the_lead(session: AsyncSession, settings: Settings,
                                                    organization: str | None, webmail: bool, accepted: bool) -> None:
    lead = await seed_lead(session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK, email=None,
                           phone=None, name="Acme Roofing LLC", listed_website="https://acme-roofing.invalid",
                           website_status=WebsiteStatus.BROKEN_SITE)
    recorder = _hunter(organization, webmail=webmail)
    await session.commit()  # the paid call reserves on its own connection: no open write
    result = await enrich_lead(session, lead, dry_settings(settings, hunter_api_key="k"),
                               hunter=HunterClient("k", http=recorder.client()))
    assert result.hunter_used and len(recorder.requests) == 1
    if accepted:
        assert result.email == "alex.smith@acme-roofing.invalid" and result.reason == ReasonCode.CONTACT_FOUND
    else:
        assert result.email is None and result.reason == ReasonCode.NO_CONTACT and lead.email is None
        assert result.errors and "not the business" in result.errors[0]


async def test_hunter_without_organization_needs_a_name_like_domain(session: AsyncSession,
                                                                    settings: Settings) -> None:
    lead = await seed_lead(session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK, email=None,
                           phone=None, name="Acme Roofing", listed_website="https://bestdeals-online.invalid",
                           website_status=WebsiteStatus.PARKED)
    await session.commit()  # the paid call reserves on its own connection: no open write
    result = await enrich_lead(session, lead, dry_settings(settings, hunter_api_key="k"),
                               hunter=HunterClient("k", http=_hunter(None).client()))
    assert result.hunter_used and result.email is None and result.reason == ReasonCode.NO_CONTACT


# --- 6. opt-out detection without false positives --------------------------------------------------------------

@pytest.mark.parametrize(("text", "names", "expected"), [
    ("Yes, I'm interested! Call me.\n\nMike\nPit Stop Auto Repair", ["Pit Stop Auto Repair"], ReplyIntent.INTERESTED),
    ("Sounds great, stop by the shop Tuesday and we can talk.", [], ReplyIntent.INTERESTED),
    ("Love it, please don't stop working on it, what does it cost?", [], ReplyIntent.INTERESTED),
    ("Thanks, got it.\nStop Leak Plumbing", ["Stop Leak Plumbing"], ReplyIntent.OTHER),
    ("Thanks, got it.\nStop Leak Plumbing", [], ReplyIntent.OPT_OUT),  # a bare "stop" alone stays conservative
    ("Please stop emailing me", [], ReplyIntent.OPT_OUT),
    ("STOP", [], ReplyIntent.OPT_OUT),
    ("stop.", [], ReplyIntent.OPT_OUT),
    ("No thanks", [], ReplyIntent.OPT_OUT),
    ("I said stop", [], ReplyIntent.OPT_OUT),
])
def test_rules_opt_out_precision(text: str, names: list[str], expected: ReplyIntent) -> None:
    assert classify_reply_rules(text, names=names) == expected


def test_opt_out_signal_levels() -> None:
    assert opt_out_signal("unsubscribe me") == "clear"
    assert opt_out_signal("STOP") == "clear"
    assert opt_out_signal("stop by Tuesday") == "none"
    assert opt_out_signal("Pit Stop Auto") == "none"
    assert opt_out_signal("I said stop") == "ambiguous"
    assert opt_out_signal("Thanks\nStop Leak Plumbing", ["Stop Leak Plumbing"]) == "none"


async def test_ambiguous_stop_goes_to_the_llm(settings: Settings) -> None:
    s = dataclasses.replace(settings, anthropic_api_key="fixture-key")
    recorder = Recorder(lambda request: httpx.Response(200, json={
        "content": [{"type": "text", "text": "INTERESTED"}], "type": "message", "role": "assistant"}))
    result = await classify_reply_detailed("Great, I said stop worrying about it, let's go", s,
                                           http=recorder.client())
    assert (result.intent, result.source, len(recorder.requests)) == (ReplyIntent.INTERESTED, "llm:anthropic", 1)
    clear = await classify_reply_detailed("Please stop emailing me", s, http=Recorder(refuse).client())
    assert clear.intent == ReplyIntent.OPT_OUT and clear.source == "rules"
    broken = Recorder(lambda request: httpx.Response(500, json={}))
    fallback = await classify_reply_detailed("Sounds great, I said stop", s, http=broken.client())
    assert fallback.intent == ReplyIntent.INTERESTED and fallback.needs_review


async def _post(session: AsyncSession, s: Settings, data: dict[str, Any]) -> Any:
    body = json.dumps(data).encode()
    return await handle_reply(session, body, s, headers={"X-WSE-Signature": sign_generic(body, REPLY_SECRET)})


async def _pitched(session: AsyncSession, s: Settings, i: int = 1, **over: Any) -> tuple[BusinessLead, OutreachMessage]:
    lead = await seed_lead(session, i=i, **over)
    message = await queue_outreach(session, lead, s)
    await session.commit()
    await send_due(session, s, now=LIVE_NOW)
    return await _lead(session, lead.id), await _fresh(session, message.id)


async def test_business_name_with_stop_is_not_an_opt_out(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead, message = await _pitched(session, s, name="Stop Leak Plumbing", email="owner@stopleak-fixture.invalid")
    result = await _post(session, s, {"from": message.to_address, "text": "Thanks, got it.\n\nMike\nStop Leak Plumbing",
                                      "message_id": "<r-stop@x.invalid>"})
    assert result.kind == "reply" and result.intent == ReplyIntent.OTHER and result.needs_review
    assert await _suppressions(session) == set()
    assert (await _lead(session, lead.id)).state == LeadState.PITCHED


# --- 7. mailbox-provider domains are not business domains ------------------------------------------------------

async def test_isp_domain_does_not_dedupe_unrelated_leads(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    await queue_outreach(session, await seed_lead(session, i=1, name="Joe's Plumbing",
                                                  email="fixture-joesplumbing@optonline.net"), s)
    other = await seed_lead(session, i=2, name="Smith Roofing", email="fixture-smithroofing@optonline.net")
    message = await queue_outreach(session, other, s)
    assert message.to_address == "fixture-smithroofing@optonline.net" and other.state == LeadState.OUTREACH_QUEUED


async def test_isp_opt_out_does_not_suppress_the_whole_domain(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead, message = await _pitched(session, s, i=1, name="Joe's Plumbing", email="fixture-joes@earthlink.net")
    result = await _post(session, s, {"from": message.to_address, "text": "Please remove me",
                                      "message_id": "<r-isp@x.invalid>"})
    assert result.kind == "opt_out"
    assert await _suppressions(session) == {(SuppressionKind.LEAD, lead.id),
                                            (SuppressionKind.EMAIL, "fixture-joes@earthlink.net")}
    unrelated = await seed_lead(session, i=2, name="Acme HVAC", email="fixture-acmehvac@earthlink.net")
    queued = await queue_outreach(session, unrelated, s)
    assert queued.status == OutreachStatus.APPROVED


async def test_business_domain_matches_hold_instead_of_disqualifying(session: AsyncSession,
                                                                     settings: Settings) -> None:
    s = dry_settings(settings)
    await queue_outreach(session, await seed_lead(session, i=1, name="Shared Plumbing",
                                                  email="owner@shared-plumbing.invalid"), s)
    sibling = await seed_lead(session, i=2, name="Shared Plumbing", email="office@shared-plumbing.invalid")
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, sibling, s)
    assert err.value.reason == "duplicate_domain" and sibling.state == LeadState.ENRICHED

    held = await seed_lead(session, i=3, name="Held Roofing", email="office@held-roofing.invalid")
    await suppress(session, SuppressionKind.DOMAIN, "held-roofing.invalid", "fixture")
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, held, s)
    assert err.value.reason == "suppressed_domain" and held.state == LeadState.ENRICHED


def test_business_email_domain_evidence() -> None:
    by_site = BusinessLead(name="Example Plumbing", listed_website="https://www.blue-pipes.invalid")
    assert guards.business_email_domain(by_site, "office@blue-pipes.invalid") == "blue-pipes.invalid"
    by_name = BusinessLead(name="Joe's Plumbing LLC", listed_website=None)
    assert guards.business_email_domain(by_name, "joe@joesplumbing.invalid") == "joesplumbing.invalid"
    assert guards.business_email_domain(by_name, "joe@optonline.net") is None
    assert guards.business_email_domain(by_name, "joe@gmail.com") is None
    generic = BusinessLead(name="Joe's Plumbing", listed_website=None)
    assert guards.business_email_domain(generic, "joe@plumbing.invalid") is None


# --- 8. bounce detection in the generic webhook ----------------------------------------------------------------

async def test_human_reply_mentioning_undeliverable_is_a_reply(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead, message = await _pitched(session, s, email="owner@undeliv-plumbing.invalid")
    text = ("Yes I'm interested! My old office address is undeliverable now, use this one.\n\n"
            "On Tue, Dec 1, 2026 at 10:00 AM Alex <hello@studio.example.com> wrote:\n> I built a free preview\n")
    result = await _post(session, s, {"from": message.to_address, "text": text, "message_id": "<r-u@x.invalid>"})
    assert result.kind == "reply" and result.intent == ReplyIntent.INTERESTED and result.lead_id == lead.id
    assert await _suppressions(session) == set()
    assert (await _lead(session, lead.id)).state == LeadState.REPLIED
    assert await schedule_followups(session, s, now=LIVE_NOW + timedelta(days=5)) == []


async def test_dsn_without_recipient_header_never_suppresses_the_operator(session: AsyncSession,
                                                                          settings: Settings) -> None:
    s = dry_settings(settings)
    lead, message = await _pitched(session, s, email="owner@dsn-plumbing.invalid")
    text = ("Delivery has failed to these recipients or groups:\n\nowner@dsn-plumbing.invalid\n\n"
            "Original message headers:\nFrom: Alex <hello@studio.example.com>\nTo: owner@dsn-plumbing.invalid\n"
            "Reply-To: hello@studio.example.com\nunrelated@elsewhere.invalid\n")
    result = await _post(session, s, {"from": "postmaster@mx.dsn-plumbing.invalid", "subject": "Undeliverable",
                                      "text": text, "message_id": "<dsn-2@mx.invalid>"})
    assert (result.kind, result.lead_id) == ("bounce", lead.id)
    assert await _suppressions(session) == {(SuppressionKind.EMAIL, "owner@dsn-plumbing.invalid")}


async def test_explicit_bounce_type_is_trusted(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead, message = await _pitched(session, s, email="owner@typed-bounce.invalid")
    result = await _post(session, s, {"type": "bounce", "from": "notifications@esp.invalid",
                                      "text": f"Final-Recipient: rfc822; {message.to_address}",
                                      "message_id": "<dsn-3@esp.invalid>"})
    assert (result.kind, result.lead_id) == ("bounce", lead.id)


# --- 9. pitch wording ------------------------------------------------------------------------------------------

async def test_pitch_does_not_claim_nothing_is_published(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    for i, evidence in enumerate(([], [INDEPENDENT_SEARCH]), start=1):
        message = await queue_outreach(session, await seed_lead(session, i=i, evidence=evidence), s)
        assert "Nothing is published" not in message.body and "only uses" not in message.body
        assert "isn't your live site" in message.body and "hidden from search engines" in message.body
        assert message.body.isascii()


# --- 10. live links must be public https ------------------------------------------------------------------------

@pytest.mark.parametrize("preview_base", ["http://localhost:8000/preview/", "https://127.0.0.1/preview/",
                                          "https://10.0.0.5/preview/", "http://previews.example.com/"])
async def test_live_gate_blocks_local_or_plain_http_links(session: AsyncSession, settings: Settings,
                                                         deliverable: None, preview_base: str) -> None:
    s = live_settings(settings, preview_base_url=preview_base)
    message = await queue_outreach(session, await seed_lead(session), s)
    await session.commit()
    recorder = Recorder(refuse)
    report = await send_due(session, s, channel=HttpEmailStandIn("k", http=recorder.client()), now=LIVE_NOW)
    assert (report.sent, report.blocked, recorder.requests) == (0, 1, [])
    blocked = await _fresh(session, message.id)
    assert "public https" in (blocked.error or "") and "example-plumbing" not in (blocked.error or "")


def test_link_problems() -> None:
    ok = "See https://app.example.com/preview/x and https://app.example.com/u/abc.\nmailto:hello@studio.example.com"
    assert guards.link_problems(ok) == []
    assert guards.link_problems("Preview: http://app.example.com/preview/x") != []
    assert guards.link_problems("Preview: https://preview.localhost/x") != []
