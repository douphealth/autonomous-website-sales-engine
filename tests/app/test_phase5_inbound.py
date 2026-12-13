"""Phase 5: reply intent (rules and optional LLM), reply webhooks (generic HMAC and Resend/Svix), opt-outs,
bounces, complaints, SMS replies and idempotent replays. Offline: LLM and Resend calls are MockTransport."""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.models import (
    BusinessLead,
    ConversionEvent,
    ConversionKind,
    OutreachMessage,
    OutreachStatus,
    Suppression,
    SuppressionKind,
)
from wse.app.outreach import (
    ReplyIntent,
    ReplyResult,
    WebhookAuthError,
    classify_reply,
    classify_reply_rules,
    handle_reply,
    queue_outreach,
    schedule_followups,
    send_due,
    sign_generic,
    sms_consent,
    strip_quoted,
)
from wse.app.outreach.inbound import verify_reply_signature, verify_svix
from wse.app.outreach.intent import DEFAULT_ANTHROPIC_MODEL, DEFAULT_OPENAI_MODEL
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode

from .test_phase5_support import LIVE_NOW, REPLY_SECRET, Recorder, dry_settings, json_body, refuse, seed_lead

#: These call paid providers directly, so they need the spend scope production code always opens.
pytestmark = pytest.mark.usefixtures("paid_scope")

QUOTED = (
    "\n\nOn Tue, Dec 1, 2026 at 10:00 AM Alex Fixture <hello@studio.example.com> wrote:\n"
    "> I built a free preview website for Example Plumbing 1.\n"
    "> To unsubscribe, visit https://app.example.com/u/x or reply \"unsubscribe\".\n"
)


@pytest.mark.parametrize(("text", "subject", "expected"), [
    ("Yes, I'm interested. Call me tomorrow.", "", ReplyIntent.INTERESTED),
    ("How much would this cost per month?", "", ReplyIntent.QUESTIONS),
    ("Who are you", "", ReplyIntent.QUESTIONS),
    ("Please remove me from your list", "", ReplyIntent.OPT_OUT),
    ("STOP", "", ReplyIntent.OPT_OUT),
    ("Not interested, thanks", "", ReplyIntent.OPT_OUT),
    ("Thanks for the note.", "", ReplyIntent.OTHER),
    ("", "Unsubscribe", ReplyIntent.OPT_OUT),
    ("ok", "Re: A free website preview for Example Plumbing 1", ReplyIntent.OTHER),
    ("Sounds good!" + QUOTED, "", ReplyIntent.INTERESTED),
    ("Looks great\n> reply \"no thanks\" and I won't follow up\n> unsubscribe", "", ReplyIntent.INTERESTED),
    ("What does it cost\n\n-----Original Message-----\nFrom: Alex\nreply unsubscribe", "", ReplyIntent.QUESTIONS),
    ("Love it, let's talk\n--\nThis is a commercial message. To unsubscribe, reply unsubscribe.", "",
     ReplyIntent.INTERESTED),
])
def test_rules_ignore_quoted_text(text: str, subject: str, expected: ReplyIntent) -> None:
    assert classify_reply_rules(text, subject) == expected


def test_strip_quoted() -> None:
    assert strip_quoted("Sounds good!" + QUOTED) == "Sounds good!"
    assert strip_quoted("Hi\nFrom: someone\nold text") == "Hi"


def _anthropic(label: str) -> Recorder:
    return Recorder(lambda request: httpx.Response(200, json={
        "id": "msg_fixture", "type": "message", "role": "assistant",
        "content": [{"type": "text", "text": label}], "stop_reason": "end_turn"}))


async def test_llm_classification_anthropic(settings: Settings) -> None:
    s = dataclasses.replace(settings, anthropic_api_key="fixture-anthropic-key")
    recorder = _anthropic("QUESTIONS")
    assert await classify_reply("Hello there" + QUOTED, s, http=recorder.client()) == ReplyIntent.QUESTIONS
    (request,) = recorder.requests
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["anthropic-version"] == "2026-10-21"
    assert request.headers["Authorization"] == "Bearer fixture-anthropic-key"
    body = json_body(request)
    assert body["model"] == DEFAULT_ANTHROPIC_MODEL and "temperature" not in body
    assert "Hello there" in body["messages"][0]["content"]
    assert "unsubscribe" not in body["messages"][0]["content"]  # quoted text is not sent


@pytest.mark.parametrize("reply", ["MAYBE", "", "INTERESTED because they asked"])
async def test_llm_invalid_label_falls_back_to_rules(settings: Settings, reply: str) -> None:
    s = dataclasses.replace(settings, anthropic_api_key="k")
    assert await classify_reply("Thanks for the note.", s, http=_anthropic(reply).client()) == ReplyIntent.OTHER


async def test_llm_failure_and_rules_precedence(settings: Settings) -> None:
    s = dataclasses.replace(settings, anthropic_api_key="k")
    broken = Recorder(lambda request: httpx.Response(500, json={"type": "error"}))
    assert await classify_reply("Who are you", s, http=broken.client()) == ReplyIntent.QUESTIONS
    # A rules opt-out never reaches the LLM, so a model can never cancel an opt-out.
    assert await classify_reply("unsubscribe me", s, http=Recorder(refuse).client()) == ReplyIntent.OPT_OUT
    # LLM_PROVIDER=none never calls a provider, even with keys set.
    off = dataclasses.replace(s, llm_provider="none", openai_api_key="k2")
    assert await classify_reply("Yes please", off, http=Recorder(refuse).client()) == ReplyIntent.INTERESTED


async def test_llm_classification_openai(settings: Settings) -> None:
    recorder = Recorder(lambda request: httpx.Response(200, json={
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "INTERESTED"}}]}))
    s = dataclasses.replace(settings, openai_api_key="fixture-openai-key", anthropic_api_key="unused",
                            llm_provider="openai")
    assert await classify_reply("Thanks for the note.", s, http=recorder.client()) == ReplyIntent.INTERESTED
    (request,) = recorder.requests
    assert str(request.url) == "https://api.openai.com/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer fixture-openai-key"
    assert json_body(request)["model"] == DEFAULT_OPENAI_MODEL
    custom = dataclasses.replace(s, llm_model="fixture-model")
    await classify_reply("Thanks", custom, http=recorder.client())
    assert json_body(recorder.requests[-1])["model"] == "fixture-model"


# --- webhook authentication ----------------------------------------------------------------------------------

async def test_reply_webhook_authentication(session: AsyncSession, settings: Settings) -> None:
    body = json.dumps({"from": "someone@unknown.invalid", "text": "hello", "message_id": "<a@b.invalid>"}).encode()
    good = {"X-WSE-Signature": sign_generic(body, REPLY_SECRET, timestamp=1_800_000_000)}
    with pytest.raises(WebhookAuthError):
        await handle_reply(session, body, settings, headers=good, now=1_800_000_000)  # no secret configured
    s = dry_settings(settings)
    for headers, now in [({}, 1_800_000_000),
                         ({"X-WSE-Signature": sign_generic(body, "wrong-secret", timestamp=1_800_000_000)},
                          1_800_000_000),
                         (good, 1_800_000_000 + 600)]:  # older than the 5 minute tolerance
        with pytest.raises(WebhookAuthError):
            await handle_reply(session, body, s, headers=headers, now=now)
    with pytest.raises(WebhookAuthError):
        await handle_reply(session, body + b" ", s, headers=good, now=1_800_000_000)
    result = await handle_reply(session, body, s, headers={"x-wse-signature": good["X-WSE-Signature"]},
                                now=1_800_000_000)
    assert result.kind == "unmatched"
    not_json = b"not json"
    with pytest.raises(ValueError):
        await handle_reply(session, not_json, s, headers={"X-WSE-Signature": sign_generic(not_json, REPLY_SECRET)})


def test_svix_reference_vector() -> None:
    # Example from https://docs.svix.com/receiving/verifying-payloads/how-manual
    secret = "whsec_plJ3nmyCDGBKInavdOK15jsl"
    payload = b'{"event_type":"ping","data":{"success":true}}'
    headers = {"svix-id": "msg_loFOjxBNrRLzqYUf", "svix-timestamp": "1731705121",
               "svix-signature": "v1,rAvfW3dJ/X/qxhsaXPOyyCGmRKsaKWcsNccKXlIktD0="}
    assert verify_svix(payload, headers, secret, now=1731705121)
    assert not verify_svix(payload, headers, secret, now=1731705121 + 3600)
    assert not verify_svix(payload + b" ", headers, secret, now=1731705121)
    multi = {**headers, "svix-signature": "v1,AAAA " + headers["svix-signature"]}
    assert verify_svix(payload, multi, secret, now=1731705121)
    s = dataclasses.replace(Settings(database_url="sqlite+aiosqlite://"), reply_webhook_secret=secret)
    assert verify_reply_signature(payload, headers, s, now=1731705121)


# --- reply effects -------------------------------------------------------------------------------------------

async def _pitched(session: AsyncSession, s: Settings, i: int = 1, **over: Any) -> tuple[BusinessLead, OutreachMessage]:
    lead = await seed_lead(session, i=i, **over)
    message = await queue_outreach(session, lead, s)
    await session.commit()
    await send_due(session, s, now=LIVE_NOW)
    fresh = await session.get(OutreachMessage, message.id, populate_existing=True)
    lead_now = await session.get(BusinessLead, lead.id, populate_existing=True)
    assert fresh is not None and lead_now is not None and lead_now.state == LeadState.PITCHED
    return lead_now, fresh


async def _post(session: AsyncSession, s: Settings, data: dict[str, Any], **kw: Any) -> ReplyResult:
    body = json.dumps(data).encode()
    return await handle_reply(session, body, s, headers={"X-WSE-Signature": sign_generic(body, REPLY_SECRET)}, **kw)


async def _suppressions(session: AsyncSession) -> set[tuple[SuppressionKind, str]]:
    return {(row.kind, row.value) for row in await session.scalars(select(Suppression))}


async def test_opt_out_reply_suppresses_and_replays_are_noops(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead, message = await _pitched(session, s, name="Optout Plumbing", email="owner@optout-plumbing.invalid")
    (follow_up,) = await schedule_followups(session, s, now=LIVE_NOW + timedelta(days=5))
    await session.commit()
    data = {"from": f"Owner <{message.to_address}>", "to": ["hello@studio.example.com"],
            "subject": "Re: A free website preview for Example Plumbing 1", "text": "Please stop emailing me." + QUOTED,
            "in_reply_to": f"<{message.id}@studio.example.com>", "message_id": "<reply-1@optout-plumbing.invalid>"}
    result = await _post(session, s, data)
    await session.commit()
    assert (result.kind, result.intent, result.lead_id, result.lead_moved) == (
        "opt_out", ReplyIntent.OPT_OUT, lead.id, True)
    fresh = await session.get(BusinessLead, lead.id, populate_existing=True)
    assert fresh is not None and fresh.state == LeadState.DISQUALIFIED and fresh.reason_code == ReasonCode.OPTED_OUT
    assert await _suppressions(session) == {(SuppressionKind.LEAD, lead.id),
                                            (SuppressionKind.EMAIL, "owner@optout-plumbing.invalid"),
                                            (SuppressionKind.DOMAIN, "optout-plumbing.invalid")}
    cancelled = await session.get(OutreachMessage, follow_up.id, populate_existing=True)
    assert cancelled is not None and cancelled.status == OutreachStatus.CANCELLED

    replay = await _post(session, s, data)
    assert replay.kind == "duplicate"
    assert await session.scalar(select(func.count()).select_from(ConversionEvent)) == 1


async def test_interested_and_question_replies(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    keen, keen_msg = await _pitched(session, s, i=1)
    curious, curious_msg = await _pitched(session, s, i=2)
    vague, vague_msg = await _pitched(session, s, i=3)
    (pending,) = [m for m in await schedule_followups(session, s, now=LIVE_NOW + timedelta(days=5))
                  if m.lead_id == keen.id]
    await session.commit()

    # Matched by sender address (no In-Reply-To).
    result = await _post(session, s, {"from": keen_msg.to_address, "text": "Yes, I'm interested!" + QUOTED,
                                      "message_id": "<r1@x.invalid>"})
    assert (result.kind, result.intent, result.lead_moved) == ("reply", ReplyIntent.INTERESTED, True)
    lead = await session.get(BusinessLead, keen.id, populate_existing=True)
    assert lead is not None and lead.state == LeadState.REPLIED and lead.reason_code == ReasonCode.REPLY_INTERESTED
    event = await session.scalar(select(ConversionEvent).where(ConversionEvent.external_id == "reply:<r1@x.invalid>"))
    assert event is not None and event.kind == ConversionKind.REPLY and event.intent == "INTERESTED"
    assert event.payload["text"] == "Yes, I'm interested!"  # the quoted original is not stored
    stopped = await session.get(OutreachMessage, pending.id, populate_existing=True)
    assert stopped is not None and stopped.status == OutreachStatus.CANCELLED

    result = await _post(session, s, {"from": "other@x.invalid", "text": "How much is it?",
                                      "in_reply_to": f"<{curious_msg.id}@studio.example.com>",
                                      "message_id": "<r2@x.invalid>"})
    lead = await session.get(BusinessLead, curious.id, populate_existing=True)
    assert result.intent == ReplyIntent.QUESTIONS and lead is not None
    assert lead.state == LeadState.REPLIED and lead.reason_code == ReasonCode.REPLY_QUESTIONS

    result = await _post(session, s, {"from": vague_msg.to_address, "text": "Received.", "message_id": "<r3@x>"})
    lead = await session.get(BusinessLead, vague.id, populate_existing=True)
    assert result.intent == ReplyIntent.OTHER and result.needs_review and not result.lead_moved
    assert lead is not None and lead.state == LeadState.PITCHED
    await session.commit()
    # Any reply stops follow-ups, including an OTHER reply.
    later = await schedule_followups(session, s, now=LIVE_NOW + timedelta(days=9))
    assert vague.id not in {m.lead_id for m in later}


async def test_bounce_suppresses_the_address_only(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead, message = await _pitched(session, s, email="owner@bounce-plumbing.invalid")
    dsn = ("This is the mail system at host mx.bounce-plumbing.invalid.\n"
           "Final-Recipient: rfc822; owner@bounce-plumbing.invalid\nAction: failed\nStatus: 5.1.1\n")
    result = await _post(session, s, {"from": "MAILER-DAEMON@mx.bounce-plumbing.invalid",
                                      "subject": "Undelivered Mail Returned to Sender", "text": dsn,
                                      "message_id": "<dsn-1@mx.invalid>"})
    assert (result.kind, result.lead_id, result.lead_moved) == ("bounce", lead.id, True)
    fresh = await session.get(BusinessLead, lead.id, populate_existing=True)
    assert fresh is not None and fresh.reason_code == ReasonCode.BOUNCED and fresh.state == LeadState.DISQUALIFIED
    assert await _suppressions(session) == {(SuppressionKind.EMAIL, "owner@bounce-plumbing.invalid")}
    assert message.to_address == "owner@bounce-plumbing.invalid"


async def test_unmatched_opt_out_is_still_honoured(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    result = await _post(session, s, {"from": "stranger@unknown-business.invalid", "text": "unsubscribe"})
    assert result.kind == "opt_out" and result.lead_id is None and result.needs_review
    assert (SuppressionKind.EMAIL, "stranger@unknown-business.invalid") in await _suppressions(session)


async def test_sms_replies(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings)
    lead, _ = await _pitched(session, s, i=1, phone="(614) 555-0131")
    result = await _post(session, s, {"from": "+1 614 555 0131", "text": "Yes, text me the link",
                                      "channel": "sms", "message_id": "SMfixture1"})
    assert result.kind == "reply" and result.lead_id == lead.id
    fresh = await session.get(BusinessLead, lead.id, populate_existing=True)
    assert fresh is not None and fresh.state == LeadState.REPLIED
    assert await sms_consent(session, fresh, "+16145550131")  # they texted us: replies by SMS are allowed

    other, _ = await _pitched(session, s, i=2, phone="(614) 555-0132")
    stop = await _post(session, s, {"from": "+16145550132", "text": "STOP", "message_id": "SMfixture2"})
    assert stop.kind == "opt_out" and stop.lead_id == other.id
    assert (SuppressionKind.PHONE, "6145550132") in await _suppressions(session)


# --- Resend inbound ------------------------------------------------------------------------------------------

SVIX_KEY = b"fixture-svix-signing-key"
SVIX_SECRET = "whsec_" + base64.b64encode(SVIX_KEY).decode()


def _svix(body: bytes, msg_id: str, ts: int) -> dict[str, str]:
    sig = base64.b64encode(hmac.new(SVIX_KEY, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
    return {"svix-id": msg_id, "svix-timestamp": str(ts), "svix-signature": f"v1,{sig}"}


async def test_resend_received_email_fetches_the_body(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings, reply_webhook_secret=SVIX_SECRET, resend_api_key="re_fixture")
    lead, message = await _pitched(session, s)
    email_id = "56761188-7520-42d8-8898-ff6fc54ce618"
    stamp = "%Y-%m-%dT%H:%M:%S.000Z"
    event = {"type": "email.received", "created_at": (LIVE_NOW + timedelta(minutes=5)).strftime(stamp), "data": {
        "email_id": email_id, "created_at": (LIVE_NOW + timedelta(seconds=299)).strftime(stamp),
        "from": message.to_address,
        "to": ["hello@studio.example.com"], "subject": "Re: A free website preview", "message_id": "<in-1@x.invalid>",
        "attachments": []}}
    body = json.dumps(event).encode()
    recorder = Recorder(lambda request: httpx.Response(200, json={
        "object": "email", "id": email_id, "text": "How much is it?" + QUOTED, "html": None,
        "headers": {"in-reply-to": f"<{message.id}@studio.example.com>"}}))
    ts = 1_800_000_000
    result = await handle_reply(session, body, s, headers=_svix(body, "msg_fixture_1", ts), http=recorder.client(),
                                now=ts)
    assert (result.kind, result.intent, result.lead_id) == ("reply", ReplyIntent.QUESTIONS, lead.id)
    (request,) = recorder.requests
    assert str(request.url) == f"https://api.resend.com/emails/receiving/{email_id}"
    assert request.headers["Authorization"] == "Bearer re_fixture"
    replay = await handle_reply(session, body, s, headers=_svix(body, "msg_fixture_1", ts), http=recorder.client(),
                                now=ts)
    assert replay.kind == "duplicate" and len(recorder.requests) == 1
    with pytest.raises(WebhookAuthError):
        await handle_reply(session, body, s, headers={**_svix(body, "msg_fixture_1", ts), "svix-id": "other"},
                           now=ts)


async def test_resend_bounce_complaint_and_ignored(session: AsyncSession, settings: Settings) -> None:
    s = dry_settings(settings, reply_webhook_secret=SVIX_SECRET)
    bounced, bounced_msg = await _pitched(session, s, i=1)
    complained, complained_msg = await _pitched(session, s, i=2)
    bounced_msg.provider_message_id = "4ef9a417-02e9-4d39-ad75-9611e0fcc33c"  # as if sent through Resend
    complained_msg.provider_message_id = "37e4414c-5e25-4dbc-a071-43552a4bd53b"
    await session.commit()
    ts = 1_800_000_000

    async def deliver(event: dict[str, Any], msg_id: str) -> ReplyResult:
        body = json.dumps(event).encode()
        return await handle_reply(session, body, s, headers=_svix(body, msg_id, ts), now=ts)

    result = await deliver({"type": "email.bounced", "data": {
        "email_id": bounced_msg.provider_message_id, "to": [bounced_msg.to_address],
        "bounce": {"type": "Permanent", "subType": "General", "message": "fixture"}}}, "msg_b")
    assert (result.kind, result.lead_id) == ("bounce", bounced.id)
    result = await deliver({"type": "email.complained", "data": {
        "email_id": complained_msg.provider_message_id, "to": [complained_msg.to_address]}}, "msg_c")
    assert (result.kind, result.lead_id) == ("opt_out", complained.id)
    fresh = await session.get(BusinessLead, complained.id, populate_existing=True)
    assert fresh is not None and fresh.reason_code == ReasonCode.OPTED_OUT
    ignored = await deliver({"type": "email.delivered", "data": {"email_id": "x", "to": ["a@b.invalid"]}}, "msg_d")
    assert ignored.kind == "ignored"
