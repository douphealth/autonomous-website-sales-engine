"""The pitch mailbox reader (IMAP, read-only) and the bounce/complaint circuit breaker."""
from __future__ import annotations

import dataclasses
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from wse.app.models import (
    BusinessLead,
    Channel,
    ConversionEvent,
    ConversionKind,
    OutreachMessage,
    OutreachStatus,
    Suppression,
    SystemState,
)
from wse.app.outreach import mailbox, reputation
from wse.app.outreach.mailbox import Fetched, poll_mailbox, to_payload
from wse.app.settings import Settings
from wse.app.states import LeadState

from .test_phase5_support import LIVE_NOW, seed_lead

OWNER = "owner@studio.example.com"


def mail_settings(settings: Settings) -> Settings:
    return dataclasses.replace(settings, imap_host="imap.example.com", smtp_user=OWNER, smtp_password="pw",
                               operator_reply_email=OWNER)


async def sent_pitch(session: AsyncSession, i: int = 1) -> tuple[BusinessLead, OutreachMessage]:
    lead = await seed_lead(session, i=i, state=LeadState.PITCHED)
    message = OutreachMessage(lead_id=lead.id, campaign_id=lead.campaign_id, channel=Channel.EMAIL,
                              to_address=lead.email or "", subject="A website for you", body="…", touch=1,
                              status=OutreachStatus.SENT, dry_run=False, idempotency_key=f"k{i}",
                              sent_at=LIVE_NOW - timedelta(days=1), provider="smtp")
    session.add(message)
    await session.flush()
    message.provider_message_id = f"<{message.id}@studio.example.com>"
    await session.commit()
    return lead, message


def reply_mail(sender: str, in_reply_to: str | None, text: str, mid: str) -> bytes:
    head = f"From: {sender}\r\nTo: {OWNER}\r\nSubject: Re: A website for you\r\nMessage-ID: <{mid}@mail.test>\r\n"
    if in_reply_to:
        head += f"In-Reply-To: {in_reply_to}\r\n"
    return (head + "Content-Type: text/plain; charset=utf-8\r\n\r\n" + text + "\r\n").encode()


def bounce_mail(recipient: str, mid: str) -> bytes:
    return (
        "From: Mail Delivery Subsystem <MAILER-DAEMON@mx.example.net>\r\n"
        f"To: {OWNER}\r\nSubject: Undelivered Mail Returned to Sender\r\nMessage-ID: <{mid}@mx.example.net>\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/report; report-type=delivery-status; boundary="B"\r\n\r\n'
        "--B\r\nContent-Type: text/plain\r\n\r\nYour message could not be delivered.\r\n"
        "--B\r\nContent-Type: message/delivery-status\r\n\r\n"
        "Reporting-MTA: dns; mx.example.net\r\n\r\n"
        f"Final-Recipient: rfc822; {recipient}\r\nAction: failed\r\nStatus: 5.1.1\r\n"
        "--B--\r\n").encode()


def complaint_mail(recipient: str, mid: str) -> bytes:
    return (
        "From: feedback@isp.example\r\n"
        f"To: {OWNER}\r\nSubject: Complaint\r\nMessage-ID: <{mid}@isp.example>\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/report; report-type=feedback-report; boundary="F"\r\n\r\n'
        "--F\r\nContent-Type: text/plain\r\n\r\nThis is an abuse report.\r\n"
        "--F\r\nContent-Type: message/feedback-report\r\n\r\n"
        f"Feedback-Type: abuse\r\nOriginal-Rcpt-To: {recipient}\r\n"
        "--F--\r\n").encode()


class FakeImap:
    """Stands in for the blocking IMAP read: serves messages above the watermark, records each call."""

    def __init__(self, messages: list[bytes], validity: int = 7) -> None:
        self.messages = messages
        self.validity = validity
        self.calls: list[tuple[int | None, int]] = []

    def __call__(self, host: str, port: int, user: str, password: str, uidvalidity: int | None, last_uid: int,
                 since: Any) -> Fetched:
        self.calls.append((uidvalidity, last_uid))
        start = last_uid if uidvalidity == self.validity else 0
        return Fetched(self.validity, [(n, raw) for n, raw in enumerate(self.messages, 1) if n > start])


def test_emails_become_reply_payloads() -> None:
    payload = to_payload(reply_mail("Pat <pat@biz.example>", "<abc@studio.example.com>", "Sounds good, call me.",
                                    "r1"))
    assert payload["from"] == "pat@biz.example" and payload["in_reply_to"] == "<abc@studio.example.com>"
    assert "Sounds good" in payload["text"] and payload["to"] == [OWNER]
    bounce = to_payload(bounce_mail("gone@biz.example", "b1"))
    assert bounce["type"] == "bounce" and "Final-Recipient: rfc822; gone@biz.example" in bounce["text"]
    complaint = to_payload(complaint_mail("angry@biz.example", "c1"))
    assert complaint["type"] == "complaint" and complaint["from"] == "angry@biz.example"


async def test_the_mailbox_poll_handles_our_mail_and_ignores_the_rest(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], session: AsyncSession) -> None:
    s = mail_settings(settings)
    replied, pitch1 = await sent_pitch(session, 1)
    bounced, pitch2 = await sent_pitch(session, 2)
    complained, pitch3 = await sent_pitch(session, 3)
    fake = FakeImap([
        reply_mail("friend@personal.example", None, "Dinner on Friday?", "p1"),  # the owner's own mail
        bounce_mail("stranger@elsewhere.example", "p2"),  # a bounce of the owner's own mail
        reply_mail(replied.email or "", pitch1.provider_message_id, "Yes, interested! What does it cost?", "r1"),
        bounce_mail(pitch2.to_address, "b1"),
        complaint_mail(pitch3.to_address, "c1"),
    ])
    report = await poll_mailbox(s, session_factory, now=LIVE_NOW, fetch=fake)
    assert report is not None
    assert (report.fetched, report.relevant, report.replies, report.bounces, report.opt_outs) == (5, 3, 1, 1, 1)
    async with session_factory() as fresh:
        kinds = sorted(str(k) for k in await fresh.scalars(select(ConversionEvent.kind)))
        assert kinds == sorted([ConversionKind.REPLY, ConversionKind.BOUNCE, ConversionKind.OPT_OUT])
        texts = " ".join(str(p) for p in await fresh.scalars(select(ConversionEvent.payload)))
        assert "Dinner" not in texts and "friend@personal" not in texts  # nothing of the owner's other mail
        suppressed = set(await fresh.scalars(select(Suppression.value)))
        assert pitch2.to_address.lower() in suppressed and pitch3.to_address.lower() in suppressed
        state = await fresh.get(SystemState, mailbox.MAILBOX_STATE_KEY)
        assert state is not None and state.value["last_uid"] == 5 and state.value["uidvalidity"] == 7

    # Not due again for 5 minutes; then only new mail is fetched, and re-reading never duplicates anything.
    assert await poll_mailbox(s, session_factory, now=LIVE_NOW + timedelta(minutes=1), fetch=fake) is None
    again = await poll_mailbox(s, session_factory, now=LIVE_NOW + timedelta(minutes=6), fetch=fake)
    assert again is not None and again.fetched == 0 and fake.calls[-1] == (7, 5)
    fake.validity = 8  # the server renumbered its messages: everything is read again, nothing is recorded twice
    reread = await poll_mailbox(s, session_factory, now=LIVE_NOW + timedelta(minutes=12), fetch=fake)
    assert reread is not None and reread.fetched == 5
    async with session_factory() as fresh:
        assert await fresh.scalar(select(func.count(ConversionEvent.id))) == 3


async def test_no_mailbox_no_poll(settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
    fake = FakeImap([])
    assert await poll_mailbox(dataclasses.replace(settings, imap_host=None), session_factory, fetch=fake) is None
    assert fake.calls == []


async def test_an_unreadable_mailbox_is_reported_and_keeps_its_watermark(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
    def broken(*args: Any) -> Fetched:
        raise OSError("connection refused")

    with pytest.raises(OSError):
        await poll_mailbox(mail_settings(settings), session_factory, now=LIVE_NOW, fetch=broken)
    async with session_factory() as fresh:
        state = await fresh.get(SystemState, mailbox.MAILBOX_STATE_KEY)
        assert state is not None and state.value["last_error"] == "OSError" and "last_uid" not in state.value


def test_the_breaker_thresholds() -> None:
    assert reputation.Reputation(sent=100, bounces=2, complaints=0).pause_reason is None  # 2 bounces: too few
    assert reputation.Reputation(sent=200, bounces=4, complaints=0).pause_reason is None  # 2.0 %: not above
    assert "bounces" in (reputation.Reputation(sent=100, bounces=3, complaints=0).pause_reason or "")
    assert "complaint" in (reputation.Reputation(sent=500, bounces=0, complaints=1).pause_reason or "")
    assert reputation.Reputation(sent=2000, bounces=0, complaints=1).pause_reason is None  # 0.05 %


async def test_high_bounces_pause_live_pitches(session: AsyncSession, settings: Settings,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    from wse.app.outreach import guards, queue_outreach, send_due

    from .test_phase5_support import HttpEmailStandIn, Recorder, live_settings

    monkeypatch.setattr(guards, "is_reserved_destination", lambda address, channel: False)
    for i in range(3):
        session.add(ConversionEvent(kind=ConversionKind.BOUNCE, source="mailbox", external_id=f"b{i}",
                                    created_at=LIVE_NOW - timedelta(days=1)))
    s = live_settings(settings)
    lead = await seed_lead(session, i=9)
    await queue_outreach(session, lead, s)
    await session.commit()
    import httpx

    recorder = Recorder(lambda request: httpx.Response(200, json={"id": "re-pause"}))
    report = await send_due(session, s, channel=HttpEmailStandIn("k", http=recorder.client()), now=LIVE_NOW)
    assert report.sent == 0 and recorder.requests == []
    assert any(p.startswith("live pitches paused: 3 bounces") for p in report.problems)
    assert await session.get(SystemState, reputation.PAUSE_STATE_KEY) is not None
    # A week later the window has moved on: the pause lifts by itself.
    later = await send_due(session, s, channel=HttpEmailStandIn("k", http=recorder.client()),
                           now=LIVE_NOW + timedelta(days=8))
    assert later.sent == 1
