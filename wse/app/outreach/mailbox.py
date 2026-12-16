"""Read the pitch mailbox over IMAP for bounces, complaints and replies to SMTP pitches.

Pitches go out through the owner's own mailbox (SMTP), so their bounces, spam complaints (ISP feedback reports)
and replies land in that inbox, not at a webhook. Every few minutes the scheduler calls :func:`poll_mailbox`:

* the inbox is opened **read-only** (``EXAMINE`` and ``BODY.PEEK``): nothing is marked read, moved or deleted;
* only mail newer than the last one seen is fetched (UID watermark in ``system_state["mailbox"]``; the first poll
  looks back :data:`FIRST_POLL_DAYS` days);
* each email is normalized like a reply-webhook payload and passed to
  :func:`~wse.app.outreach.inbound.process_reply` **only when it concerns our outreach**
  (:func:`~wse.app.outreach.inbound.concerns_outreach`): the owner's other mail never enters the engine;
* bounces suppress the address and stop the lead, complaints and opt-out replies suppress the contact, other
  replies stop the follow-ups and alert the owner. Re-reading a message is harmless (events are keyed on the
  email's Message-ID).

IMAP user and password default to the SMTP ones. Without IMAP_HOST nothing is polled (going live is blocked then,
see :func:`wse.app.outreach.pitch.live_blockers`).
"""
from __future__ import annotations

import asyncio
import dataclasses
import email
import imaplib
import logging
import re
import ssl
from dataclasses import dataclass
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage, Message
from email.utils import getaddresses, parseaddr
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..models import SystemState, utcnow
from ..settings import Settings
from .inbound import concerns_outreach, parse_reply_payload, process_reply

log = logging.getLogger("wse.app.outreach.mailbox")

MAILBOX_STATE_KEY = "mailbox"
POLL_EVERY = timedelta(minutes=5)
FIRST_POLL_DAYS = 30
MAX_PER_POLL = 200
MAX_TEXT = 20_000
IMAP_TIMEOUT_S = 30.0
_TAGS = re.compile(r"<[^>]+>")


@dataclass(frozen=True, slots=True)
class Fetched:
    uidvalidity: int
    messages: list[tuple[int, bytes]]


@dataclass
class PollReport:
    fetched: int = 0
    relevant: int = 0
    bounces: int = 0
    opt_outs: int = 0
    replies: int = 0
    failed: int = 0


def credentials(settings: Settings) -> tuple[str, str, str] | None:
    """(host, user, password), or None when the mailbox is not configured."""
    user = settings.imap_user or settings.smtp_user
    password = settings.imap_password or settings.smtp_password
    if not (settings.imap_host and user and password):
        return None
    return settings.imap_host, user, password


def _fetch(host: str, port: int, user: str, password: str, uidvalidity: int | None, last_uid: int,
           since: datetime) -> Fetched:
    """Blocking IMAP read (run in a thread): new messages of INBOX, read-only."""
    conn = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=IMAP_TIMEOUT_S)
    try:
        conn.login(user, password)
        typ, _ = conn.select("INBOX", readonly=True)
        if typ != "OK":
            raise RuntimeError("the IMAP server refused to open INBOX")
        raw_validity = (conn.response("UIDVALIDITY")[1] or [b"0"])[0]
        validity = int(raw_validity or 0)
        if uidvalidity == validity and last_uid > 0:
            typ, data = conn.uid("SEARCH", "UID", f"{last_uid + 1}:*")
        else:
            typ, data = conn.uid("SEARCH", "SINCE", since.strftime("%d-%b-%Y"))
        if typ != "OK":
            raise RuntimeError("the IMAP search failed")
        uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > (last_uid if uidvalidity == validity
                                                                               else 0))
        out: list[tuple[int, bytes]] = []
        for uid in uids[:MAX_PER_POLL]:
            typ, parts = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
            raw = next((p[1] for p in parts or [] if isinstance(p, tuple) and len(p) > 1), None)
            if typ == "OK" and isinstance(raw, bytes):
                out.append((uid, raw))
        return Fetched(validity, out)
    finally:
        try:
            conn.logout()
        except Exception as exc:  # noqa: BLE001 - the session is over either way
            log.debug("mailbox: logout failed (%s)", type(exc).__name__)


def _text_of(msg: Message) -> str:
    """Readable text of an email: its plain-text parts, a delivery-status report as written, else stripped HTML."""
    plain: list[str] = []
    html: list[str] = []
    for part in msg.walk():
        ctype = part.get_content_type()
        if part.is_multipart() and ctype != "message/delivery-status":
            continue
        if ctype == "message/delivery-status":
            plain.append("\n".join(str(block) for block in (part.get_payload() or [])))
            continue
        if part.get_content_disposition() == "attachment":
            continue
        if ctype in ("text/plain", "text/html"):
            try:
                body = part.get_content() if isinstance(part, EmailMessage) else str(part.get_payload(decode=True))
            except (LookupError, ValueError):
                continue
            (plain if ctype == "text/plain" else html).append(str(body))
    text = "\n".join(plain) if plain else _TAGS.sub(" ", "\n".join(html))
    return text[:MAX_TEXT]


def _feedback_recipient(msg: Message) -> str | None:
    """The complaining recipient of an ISP feedback report (ARF): Original-Rcpt-To, else the reported mail's To."""
    for part in msg.walk():
        if part.get_content_type() == "message/feedback-report":
            report = "\n".join(str(block) for block in (part.get_payload() or []))
            found = re.search(r"(?im)^Original-Rcpt-To:\s*<?([^\s>]+@[^\s>]+)>?", report)
            if found:
                return found.group(1)
        if part.get_content_type() == "message/rfc822":
            inner = part.get_payload()
            first = inner[0] if isinstance(inner, list) and inner else None
            if isinstance(first, Message) and first.get("To"):
                return parseaddr(str(first.get("To")))[1] or None
    return None


def to_payload(raw: bytes) -> dict[str, Any]:
    """An email as a generic reply-webhook payload (:func:`~wse.app.outreach.inbound.parse_reply_payload`)."""
    msg = email.message_from_bytes(raw, policy=policy.default)
    payload: dict[str, Any] = {
        "from": parseaddr(str(msg.get("From") or ""))[1],
        "to": [address for _name, address in getaddresses([str(v) for v in msg.get_all("To") or []]) if address],
        "subject": str(msg.get("Subject") or "")[:500],
        "message_id": str(msg.get("Message-ID") or "").strip() or None,
        "in_reply_to": str(msg.get("In-Reply-To") or "").strip() or None,
        "text": _text_of(msg),
    }
    if msg.get_content_type() == "multipart/report" and msg.get_param("report-type") == "feedback-report":
        recipient = _feedback_recipient(msg)
        if recipient:
            payload.update({"type": "complaint", "from": recipient})
    elif msg.get_content_type() == "multipart/report" and msg.get_param("report-type") == "delivery-status":
        payload["type"] = "bounce"
    return payload


async def _load_state(session: AsyncSession) -> dict[str, Any]:
    row = await session.get(SystemState, MAILBOX_STATE_KEY)
    return dict(row.value or {}) if row is not None else {}


async def _save_state(session: AsyncSession, value: dict[str, Any], now: datetime) -> None:
    row = await session.get(SystemState, MAILBOX_STATE_KEY)
    if row is None:
        session.add(SystemState(key=MAILBOX_STATE_KEY, value=value, version=1, updated_at=now))
    else:
        row.value, row.version, row.updated_at = value, row.version + 1, now


def _due(state: dict[str, Any], now: datetime) -> bool:
    raw = state.get("last_poll_at")
    try:
        return not isinstance(raw, str) or datetime.fromisoformat(raw) + POLL_EVERY <= now
    except ValueError:
        return True


async def poll_mailbox(settings: Settings, session_factory: async_sessionmaker[AsyncSession], *,
                       now: datetime | None = None, force: bool = False,
                       fetch: Any = None) -> PollReport | None:
    """Read new mail once (every :data:`POLL_EVERY` unless ``force``). None when not configured or not due.
    Raises when the mailbox cannot be read (the scheduler records it); the watermark then stays put."""
    creds = credentials(settings)
    if creds is None:
        return None
    now = now or utcnow()
    async with session_factory() as session:
        state = await _load_state(session)
    if not force and not _due(state, now):
        return None
    host, user, password = creds
    validity = state.get("uidvalidity") if isinstance(state.get("uidvalidity"), int) else None
    last_uid = int(state.get("last_uid") or 0) if validity is not None else 0
    reader = fetch or _fetch
    try:
        fetched: Fetched = await asyncio.to_thread(reader, host, settings.imap_port, user, password, validity,
                                                   last_uid, now - timedelta(days=FIRST_POLL_DAYS))
    except Exception as exc:
        async with session_factory() as session:
            await _save_state(session, {**state, "last_poll_at": now.isoformat(),
                                        "last_error": type(exc).__name__}, now)
            await session.commit()
        raise
    report = PollReport(fetched=len(fetched.messages))
    newest = last_uid if fetched.uidvalidity == validity else 0
    for uid, raw in fetched.messages:
        newest = max(newest, uid)
        try:
            reply = parse_reply_payload(to_payload(raw))
            if reply is None:
                continue
            reply = dataclasses.replace(reply, source="mailbox")
            async with session_factory() as session:
                if not await concerns_outreach(session, reply, settings):
                    continue
                report.relevant += 1
                result = await process_reply(session, reply, settings)
                await session.commit()
            if result.kind == "bounce":
                report.bounces += 1
            elif result.kind == "opt_out":
                report.opt_outs += 1
            elif result.kind in ("reply", "unmatched"):
                report.replies += 1
        except Exception as exc:  # one unreadable email never blocks the others
            report.failed += 1
            log.warning("mailbox: an email could not be processed (%s)", type(exc).__name__)
    async with session_factory() as session:
        await _save_state(session, {"uidvalidity": fetched.uidvalidity, "last_uid": newest,
                                    "last_poll_at": now.isoformat(), "last_error": None,
                                    "last_report": {"fetched": report.fetched, "relevant": report.relevant}}, now)
        await session.commit()
    return report


__all__ = ["MAILBOX_STATE_KEY", "POLL_EVERY", "Fetched", "PollReport", "credentials", "poll_mailbox", "to_payload"]
