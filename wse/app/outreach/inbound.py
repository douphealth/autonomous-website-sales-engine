"""Inbound replies, bounces, complaints and unsubscribe links.

Webhook authentication (``REPLY_WEBHOOK_SECRET``), either scheme:

* Generic JSON webhooks: header ``X-WSE-Signature: t=<unix>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">``, the
  same scheme (and verifier, :func:`wse.sales.payments.verify_signature`, 300 s tolerance) as Stripe.
* Resend webhooks (Svix): ``svix-id``/``svix-timestamp``/``svix-signature`` headers, base64 HMAC-SHA256 of
  ``"<id>.<timestamp>.<raw body>"`` keyed with the base64 part of a ``whsec_`` secret
  (https://resend.com/docs/webhooks/verify-webhooks-requests, https://docs.svix.com/receiving/verifying-payloads/how-manual).

Payload formats:

* Generic: ``{"from", "to", "subject", "text", "in_reply_to", "message_id"}`` plus optional ``"type"``
  (``reply`` | ``bounce`` | ``complaint``) and ``"channel"`` (``email`` | ``sms``; a phone-number sender means SMS).
* Resend events ``email.received`` (no body in the webhook: the text is fetched from
  ``GET https://api.resend.com/emails/receiving/{email_id}`` when RESEND_API_KEY is set,
  https://resend.com/docs/api-reference/emails/retrieve-received-email), ``email.bounced`` and
  ``email.complained`` (https://resend.com/docs/webhooks/event-types). Other event types are ignored.

Bounces: a generic payload is a bounce when its ``type`` says so, or when it comes from a delivery-status sender
(mailer-daemon, postmaster...) or carries ``Final-Recipient``/``Original-Recipient`` DSN fields. Words such as
"undeliverable" in a human reply never make it a bounce, and an inferred bounce whose sender is one of our
recipients is processed as that lead's reply. Only addresses we actually sent outreach to are suppressed, never
the operator's own address.

Effects: OPT_OUT/complaint -> suppression (address, lead, evidenced business domain) + DISQUALIFIED/OPTED_OUT;
bounce -> suppression of the address + DISQUALIFIED/BOUNCED; INTERESTED/QUESTIONS -> REPLIED; every reply cancels
pending follow-ups. Each event is one ConversionEvent row, idempotent on ``external_id`` (a redelivered webhook
is a no-op).
"""
from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ...sales.outreach import DSN_RECIPIENT
from ...sales.payments import WEBHOOK_TOLERANCE_S, verify_signature
from ...sitegen.content import display_name
from ...text import phone_key
from ...verify.page import parse as parse_html
from ..alerts import Alert, notify_after_commit
from ..models import BusinessLead, Channel, ConversionEvent, ConversionKind, OutreachMessage, SuppressionKind
from ..settings import Settings
from ..states import LeadState, ReasonCode, can_transition, is_terminal, transition
from . import guards
from .channels import e164
from .errors import WebhookAuthError
from .intent import ReplyIntent, classify_reply_detailed, strip_quoted
from .orchestrator import cancel_pending
from .tokens import verify_unsubscribe_token

log = logging.getLogger("wse.app.outreach")

RESEND_API = "https://api.resend.com"
SIGNATURE_HEADER = "x-wse-signature"
_HEX_ID = re.compile(r"^[0-9a-f]{32}$")
_EMAIL_IN_TEXT = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
#: Local parts of delivery-status (DSN) senders.
DSN_SENDER = re.compile(r"^(?:mailer-?daemon|mail-?daemon|postmaster|mail\.?delivery\.?(?:subsystem|system)|"
                        r"bounces?|returned-?mail|mdaemon|mailerdaemon)$", re.I)
MAX_STORED_TEXT = 2000


@dataclass(frozen=True, slots=True)
class InboundReply:
    """A normalized inbound event (already authenticated)."""

    sender: str
    recipients: tuple[str, ...] = ()
    subject: str = ""
    text: str = ""
    in_reply_to: str | None = None
    message_id: str | None = None
    channel: Channel = Channel.EMAIL
    is_bounce: bool = False
    is_complaint: bool = False
    bounced_addresses: tuple[str, ...] = ()
    provider_ref: str | None = None  # Resend email_id (our sent message for bounces, the inbound mail otherwise)
    external_id: str | None = None
    source: str = "reply_webhook"
    bounce_inferred: bool = False  # a bounce read from the sender/DSN fields, not declared by the payload type


@dataclass(frozen=True, slots=True)
class ReplyResult:
    """Outcome: ``kind`` is reply | opt_out | bounce | ignored | duplicate | unmatched."""

    kind: str
    intent: ReplyIntent | None = None
    lead_id: str | None = None
    event_id: str | None = None
    lead_moved: bool = False
    suppressed: int = 0
    cancelled: int = 0
    needs_review: bool = False
    classifier: str | None = None


@dataclass(frozen=True, slots=True)
class UnsubscribeResult:
    """``status`` is unsubscribed | already | invalid."""

    status: str
    lead_id: str | None = None


def _lower_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items()}


def _svix_key(secret: str) -> bytes:
    if secret.startswith("whsec_"):
        try:
            return base64.b64decode(secret[len("whsec_"):], validate=False)
        except (binascii.Error, ValueError):
            return secret.encode("utf-8")
    return secret.encode("utf-8")


def verify_svix(raw_body: bytes, headers: Mapping[str, str], secret: str, *, now: float | None = None) -> bool:
    h = _lower_headers(headers)
    msg_id = h.get("svix-id") or h.get("webhook-id") or ""
    stamp = h.get("svix-timestamp") or h.get("webhook-timestamp") or ""
    signatures = h.get("svix-signature") or h.get("webhook-signature") or ""
    if not (msg_id and stamp and signatures):
        return False
    try:
        ts = int(stamp)
    except ValueError:
        return False
    if abs((time.time() if now is None else now) - ts) > WEBHOOK_TOLERANCE_S:
        return False
    signed = f"{msg_id}.{stamp}.".encode() + raw_body
    expected = base64.b64encode(hmac.new(_svix_key(secret), signed, hashlib.sha256).digest()).decode("ascii")
    for entry in signatures.split():
        version, _, value = entry.partition(",")
        if version == "v1" and hmac.compare_digest(expected, value):
            return True
    return False


def sign_generic(raw_body: bytes, secret: str, *, timestamp: int | None = None) -> str:
    """``X-WSE-Signature`` value for ``raw_body`` (for senders and tests)."""
    ts = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode("utf-8"), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def verify_reply_signature(raw_body: bytes, headers: Mapping[str, str], settings: Settings, *,
                           now: float | None = None) -> bool:
    """True when the request carries a valid signature under REPLY_WEBHOOK_SECRET (either scheme)."""
    secret = settings.reply_webhook_secret
    if not secret:
        return False
    h = _lower_headers(headers)
    if "svix-signature" in h or "webhook-signature" in h:
        return verify_svix(raw_body, h, secret, now=now)
    header = h.get(SIGNATURE_HEADER)
    return bool(header) and verify_signature(raw_body, header or "", secret, now=now)


def _first(value: Any) -> str:
    if isinstance(value, list):
        return str(value[0]) if value else ""
    return str(value) if value is not None else ""


def _all(value: Any) -> tuple[str, ...]:
    if isinstance(value, list):
        return tuple(str(v) for v in value if v)
    return (str(value),) if value else ()


def _bare_address(value: str) -> str:
    match = re.search(r"<([^>]+)>", value or "")
    return (match.group(1) if match else value or "").strip()


def is_dsn_sender(sender: str) -> bool:
    """True for a delivery-status sender such as ``MAILER-DAEMON@...`` or ``postmaster@...``."""
    local = (sender or "").rsplit("@", 1)[0].strip()
    return bool(local) and "@" in (sender or "") and bool(DSN_SENDER.fullmatch(local))


def parse_reply_payload(data: Mapping[str, Any], *, delivery_id: str | None = None) -> InboundReply | None:
    """Normalize a generic or Resend payload; None for event types that need no action."""
    event_type = data.get("type")
    inner = data.get("data")
    if isinstance(event_type, str) and event_type.startswith("email.") and isinstance(inner, Mapping):
        email_id = str(inner.get("email_id") or "") or None
        external = f"resend:{event_type}:{email_id or delivery_id or ''}"
        common: dict[str, Any] = {"subject": str(inner.get("subject") or ""), "provider_ref": email_id,
                                  "external_id": external, "source": "resend"}
        if event_type == "email.received":
            return InboundReply(sender=_bare_address(_first(inner.get("from"))), recipients=_all(inner.get("to")),
                                message_id=str(inner.get("message_id") or "") or None, **common)
        if event_type == "email.bounced":
            return InboundReply(sender="", is_bounce=True, bounced_addresses=_all(inner.get("to")), **common)
        if event_type == "email.complained":
            return InboundReply(sender=_bare_address(_first(inner.get("to"))), is_complaint=True, **common)
        return None
    sender = _bare_address(_first(data.get("from")))
    kind = str(data.get("type") or data.get("event") or "reply").lower()
    channel_raw = str(data.get("channel") or "").lower()
    is_sms = channel_raw == Channel.SMS.value or ("@" not in sender and bool(phone_key(sender)))
    text = str(data.get("text") or "")
    subject = str(data.get("subject") or "")
    message_id = str(data.get("message_id") or "") or None
    declared = kind in ("bounce", "bounced")
    dsn_fields = DSN_RECIPIENT.findall(text)
    # Words like "undeliverable" in a human reply are not a bounce: only the payload type, a DSN sender or DSN
    # recipient fields make one.
    inferred = not declared and not is_sms and (is_dsn_sender(sender) or bool(dsn_fields))
    bounce = declared or inferred
    bounced: tuple[str, ...] = ()
    if bounce:
        bounced = tuple(dict.fromkeys(a.lower().strip(".") for a in (
            dsn_fields or _EMAIL_IN_TEXT.findall(text[:4000])) if a.lower() != sender.lower()))
    return InboundReply(
        sender=sender, recipients=_all(data.get("to")), subject=subject, text=text,
        in_reply_to=str(data.get("in_reply_to") or "") or None, message_id=message_id,
        channel=Channel.SMS if is_sms else Channel.EMAIL, is_bounce=bounce,
        is_complaint=kind in ("complaint", "complained", "spam"), bounced_addresses=bounced, bounce_inferred=inferred,
        external_id=f"reply:{message_id}" if message_id else (f"reply:delivery:{delivery_id}" if delivery_id else None))


async def fetch_resend_received(email_id: str, settings: Settings, *, http: httpx.AsyncClient | None = None
                                ) -> tuple[str, str | None]:
    """(plain text, In-Reply-To) of a received email via Resend's Receiving API; ("", None) when unavailable."""
    if not settings.resend_api_key or not re.fullmatch(r"[0-9A-Za-z-]{8,64}", email_id):
        return "", None
    url = f"{RESEND_API}/emails/receiving/{email_id}"
    headers = {"Authorization": f"Bearer {settings.resend_api_key}"}
    try:
        if http is not None:
            response = await http.get(url, headers=headers, timeout=settings.http_timeout_s)
        else:
            async with httpx.AsyncClient(timeout=settings.http_timeout_s) as client:
                response = await client.get(url, headers=headers)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("resend received-email fetch failed (%s)", type(exc).__name__)
        return "", None
    if not isinstance(data, dict):
        return "", None
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        html = data.get("html")
        text = parse_html(html).text if isinstance(html, str) else ""
    mail_headers = data.get("headers") if isinstance(data.get("headers"), dict) else {}
    in_reply_to = None
    for key, value in (mail_headers or {}).items():
        if str(key).lower() == "in-reply-to" and isinstance(value, str):
            in_reply_to = value
    return text, in_reply_to


async def _match(session: AsyncSession, reply: InboundReply) -> tuple[OutreachMessage | None, BusinessLead | None]:
    message: OutreachMessage | None = None
    if reply.provider_ref:
        message = await session.scalar(select(OutreachMessage).where(
            OutreachMessage.provider_message_id == reply.provider_ref).limit(1))
    if message is None and reply.in_reply_to:
        ref = reply.in_reply_to.strip().strip("<>").strip()
        local = ref.split("@", 1)[0]
        if _HEX_ID.fullmatch(local):
            message = await session.get(OutreachMessage, local)
        if message is None and ref:
            message = await session.scalar(select(OutreachMessage).where(
                OutreachMessage.provider_message_id.in_([ref, f"<{ref}>"])).limit(1))
    addresses: list[str] = []
    if reply.is_bounce:
        addresses += [a.lower() for a in reply.bounced_addresses]
    elif reply.channel == Channel.SMS:
        phone = e164(reply.sender)
        if phone:
            addresses.append(phone)
    elif reply.sender:
        addresses.append(reply.sender.lower())
    for address in addresses:
        if message is not None:
            break
        message = await session.scalar(select(OutreachMessage).where(OutreachMessage.to_address == address)
                                       .order_by(OutreachMessage.created_at.desc()).limit(1))
    if message is not None:
        return message, await session.get(BusinessLead, message.lead_id)
    if reply.channel == Channel.SMS and not reply.is_bounce:
        return None, await _lead_by_phone(session, reply.sender)
    return None, None


async def _lead_by_phone(session: AsyncSession, sender: str) -> BusinessLead | None:
    """An SMS from a lead we are talking to (by email) is matched on its listed phone number."""
    key = phone_key(sender)
    if not key:
        return None
    rows = await session.execute(
        select(BusinessLead.id, BusinessLead.phone).where(
            BusinessLead.state.in_([LeadState.OUTREACH_QUEUED, LeadState.PITCHED, LeadState.REPLIED]),
            BusinessLead.phone.is_not(None)).order_by(BusinessLead.state_changed_at.desc()).limit(5000))
    for lead_id, phone in rows:
        if phone_key(phone or "") == key:
            return await session.get(BusinessLead, lead_id)
    return None


async def _claim_event(session: AsyncSession, event: ConversionEvent) -> bool:
    """Insert the event under a savepoint; False if its external_id was already recorded (replay)."""
    if event.external_id:
        found = await session.scalar(select(ConversionEvent.id).where(ConversionEvent.external_id == event.external_id))
        if found is not None:
            return False
    try:
        async with session.begin_nested():
            session.add(event)
    except IntegrityError:
        return False
    return True


async def _disqualify(session: AsyncSession, lead: BusinessLead | None, reason: ReasonCode,
                      detail: Mapping[str, Any]) -> bool:
    if lead is None:
        return False
    await session.refresh(lead)
    if is_terminal(lead.state) or not can_transition(lead.state, LeadState.DISQUALIFIED):
        return False
    return await transition(session, lead, LeadState.DISQUALIFIED, reason, detail=detail)


def _derived_external_id(reply: InboundReply) -> str:
    basis = "|".join([reply.source, reply.sender.lower(), reply.subject, reply.text[:4000], reply.in_reply_to or "",
                      ",".join(reply.bounced_addresses)])
    return "reply:sha256:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:40]


async def _is_recipient(session: AsyncSession, address: str) -> bool:
    """True when we have an outreach message to ``address``."""
    key = (address or "").strip().lower()
    if not key:
        return False
    found = await session.scalar(select(OutreachMessage.id).where(
        func.lower(OutreachMessage.to_address) == key).limit(1))
    return found is not None


async def _screen_bounce(session: AsyncSession, reply: InboundReply, settings: Settings) -> InboundReply:
    """An inferred bounce sent by one of our recipients is that lead's reply; otherwise keep only bounced
    addresses we sent outreach to, never the operator's own."""
    if reply.bounce_inferred and reply.sender and await _is_recipient(session, reply.sender):
        return dataclasses.replace(reply, is_bounce=False, bounce_inferred=False, bounced_addresses=())
    kept = [address for address in reply.bounced_addresses
            if not guards.is_operator_address(address, settings) and await _is_recipient(session, address)]
    return dataclasses.replace(reply, bounced_addresses=tuple(kept))


async def concerns_outreach(session: AsyncSession, reply: InboundReply, settings: Settings) -> bool:
    """True when an inbound email is about our outreach: a bounce naming an address we emailed or referencing one
    of our messages, or mail that answers one of our messages or comes from an address we emailed. A mailbox poll
    (wse.app.outreach.mailbox) passes only these on, so the owner's other mail never enters the engine."""
    if reply.is_bounce:
        screened = await _screen_bounce(session, reply, settings)
        if not screened.is_bounce:
            return True  # an inferred "bounce" that is really a reply from one of our recipients
        if screened.bounced_addresses:
            return True
        message, _lead = await _match(session, screened)  # in_reply_to only: no addresses are left
        return message is not None
    if reply.in_reply_to:
        message, _lead = await _match(session, dataclasses.replace(reply, sender=""))
        if message is not None:
            return True
    return bool(reply.sender) and await _is_recipient(session, reply.sender)


def _lead_names(lead: BusinessLead | None) -> list[str]:
    if lead is None or not lead.name:
        return []
    return [lead.name, display_name(lead.name)]


async def process_reply(session: AsyncSession, reply: InboundReply, settings: Settings, *,
                        http: httpx.AsyncClient | None = None) -> ReplyResult:
    """Apply an authenticated inbound event. Does not commit."""
    external_id = reply.external_id or _derived_external_id(reply)
    if await session.scalar(select(ConversionEvent.id).where(ConversionEvent.external_id == external_id)) is not None:
        return ReplyResult(kind="duplicate")
    if reply.is_bounce:
        reply = await _screen_bounce(session, reply, settings)
    message, lead = await _match(session, reply)
    lead_id = lead.id if lead is not None else None
    campaign_id = lead.campaign_id if lead is not None else None
    base_payload: dict[str, Any] = {"channel": reply.channel.value, "message_id": message.id if message else None,
                                    "source": reply.source}

    if reply.is_bounce:
        addresses = list(reply.bounced_addresses) or ([message.to_address] if message is not None else [])
        event = ConversionEvent(lead_id=lead_id, campaign_id=campaign_id, kind=ConversionKind.BOUNCE,
                                source=reply.source, external_id=external_id,
                                payload={**base_payload, "addresses": len(addresses)})
        if not await _claim_event(session, event):
            return ReplyResult(kind="duplicate")
        suppressed = 0
        for address in addresses:  # the address only: other mailboxes at the domain may be fine
            suppressed += await guards.suppress(session, SuppressionKind.EMAIL, address, "bounce")
        cancelled = await cancel_pending(session, lead.id, reason="bounced") if lead is not None else 0
        moved = await _disqualify(session, lead, ReasonCode.BOUNCED, {"event": external_id})
        return ReplyResult(kind="bounce", lead_id=lead_id, event_id=event.id, lead_moved=moved, suppressed=suppressed,
                           cancelled=cancelled, needs_review=lead is None)

    own_text = strip_quoted(reply.text)
    review = False
    if reply.is_complaint:
        intent, classifier = ReplyIntent.OPT_OUT, "complaint"
    else:
        result = await classify_reply_detailed(reply.text, settings, subject=reply.subject, names=_lead_names(lead),
                                               http=http)
        intent, classifier, review = result.intent, result.source, result.needs_review
    payload = {**base_payload, "intent": intent.value, "classifier": classifier, "subject": reply.subject[:200],
               "text": own_text[:MAX_STORED_TEXT]}
    if review:
        payload["needs_review"] = True
    if reply.channel == Channel.SMS:
        payload["phone"] = phone_key(reply.sender)
    if intent == ReplyIntent.OPT_OUT:
        event = ConversionEvent(lead_id=lead_id, campaign_id=campaign_id, kind=ConversionKind.OPT_OUT,
                                source=reply.source, external_id=external_id, intent=intent.value, payload=payload)
        if not await _claim_event(session, event):
            return ReplyResult(kind="duplicate")
        reason = "complaint" if reply.is_complaint else "opt_out"
        sender = reply.sender if reply.sender and not guards.is_operator_address(reply.sender, settings) else None
        suppressed = await guards.suppress_contact(session, lead=lead, address=sender, channel=reply.channel,
                                                   reason=reason)
        if message is not None and message.to_address.lower() != (reply.sender or "").lower():
            suppressed += await guards.suppress_contact(session, lead=lead, address=message.to_address,
                                                        channel=Channel(message.channel), reason=reason)
        cancelled = await cancel_pending(session, lead.id, reason="opted_out") if lead is not None else 0
        moved = await _disqualify(session, lead, ReasonCode.OPTED_OUT, {"event": external_id})
        return ReplyResult(kind="opt_out", intent=intent, lead_id=lead_id, event_id=event.id, lead_moved=moved,
                           suppressed=suppressed, cancelled=cancelled, needs_review=lead is None or review,
                           classifier=classifier)

    event = ConversionEvent(lead_id=lead_id, campaign_id=campaign_id, kind=ConversionKind.REPLY, source=reply.source,
                            external_id=external_id, intent=intent.value, payload=payload)
    if not await _claim_event(session, event):
        return ReplyResult(kind="duplicate")
    if lead is None:
        return ReplyResult(kind="unmatched", intent=intent, event_id=event.id, needs_review=True, classifier=classifier)
    cancelled = await cancel_pending(session, lead.id, reason="replied", min_touch=2)
    moved = False
    if intent in (ReplyIntent.INTERESTED, ReplyIntent.QUESTIONS):
        await session.refresh(lead)
        if can_transition(lead.state, LeadState.REPLIED):
            reason = ReasonCode.REPLY_INTERESTED if intent == ReplyIntent.INTERESTED else ReasonCode.REPLY_QUESTIONS
            moved = await transition(session, lead, LeadState.REPLIED, reason, detail={"event": external_id})
    mood = {ReplyIntent.INTERESTED: "is interested", ReplyIntent.QUESTIONS: "has questions"}.get(intent, "replied")
    notify_after_commit(session, settings, Alert(
        "reply", f"New reply from {lead.name}"[:200],
        f"{lead.name} {mood}. Open the dashboard to read the reply and answer it from your inbox."))
    return ReplyResult(kind="reply", intent=intent, lead_id=lead.id, event_id=event.id, lead_moved=moved,
                       cancelled=cancelled, needs_review=intent == ReplyIntent.OTHER or review, classifier=classifier)


async def handle_reply(session: AsyncSession, payload: bytes | str, settings: Settings, *,
                       headers: Mapping[str, str], http: httpx.AsyncClient | None = None,
                       now: float | None = None) -> ReplyResult:
    """Authenticate (HMAC, see module doc) and apply a reply webhook. ``payload`` is the raw request body.

    Raises :class:`WebhookAuthError` when REPLY_WEBHOOK_SECRET is unset or the signature is missing, wrong or
    older than 5 minutes, and ``ValueError`` for a body that is not a JSON object. Does not commit.
    """
    raw = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
    if not settings.reply_webhook_secret:
        raise WebhookAuthError("REPLY_WEBHOOK_SECRET is not configured")
    if not verify_reply_signature(raw, headers, settings, now=now):
        raise WebhookAuthError("invalid reply webhook signature")
    try:
        data = json.loads(raw)
    except ValueError:
        raise ValueError("reply webhook body is not JSON") from None
    if not isinstance(data, dict):
        raise ValueError("reply webhook body must be a JSON object")
    h = _lower_headers(headers)
    reply = parse_reply_payload(data, delivery_id=h.get("svix-id") or h.get("webhook-id"))
    if reply is None:
        return ReplyResult(kind="ignored")
    if reply.external_id and await session.scalar(
            select(ConversionEvent.id).where(ConversionEvent.external_id == reply.external_id)) is not None:
        return ReplyResult(kind="duplicate")  # a redelivery: no provider call, no changes
    if reply.source == "resend" and not reply.is_bounce and not reply.is_complaint and reply.provider_ref:
        text, in_reply_to = await fetch_resend_received(reply.provider_ref, settings, http=http)
        reply = dataclasses.replace(reply, text=text, in_reply_to=in_reply_to, provider_ref=None)
    return await process_reply(session, reply, settings, http=http)


async def unsubscribe(session: AsyncSession, token: str, settings: Settings) -> UnsubscribeResult:
    """Honour an unsubscribe link (GET or RFC 8058 one-click POST). Idempotent. Does not commit."""
    message_id = verify_unsubscribe_token(token, settings)
    if message_id is None:
        return UnsubscribeResult(status="invalid")
    message = await session.get(OutreachMessage, message_id)
    if message is None:
        return UnsubscribeResult(status="invalid")
    lead = await session.get(BusinessLead, message.lead_id)
    event = ConversionEvent(lead_id=message.lead_id, campaign_id=message.campaign_id, kind=ConversionKind.OPT_OUT,
                            source="unsubscribe_link", external_id=f"unsubscribe:{message_id}",
                            intent=ReplyIntent.OPT_OUT.value,
                            payload={"channel": Channel(message.channel).value, "message_id": message_id})
    if not await _claim_event(session, event):
        return UnsubscribeResult(status="already", lead_id=message.lead_id)
    await guards.suppress_contact(session, lead=lead, address=message.to_address, channel=Channel(message.channel),
                                  reason="unsubscribe_link")
    await cancel_pending(session, message.lead_id, reason="opted_out")
    await _disqualify(session, lead, ReasonCode.OPTED_OUT, {"event": event.external_id})
    return UnsubscribeResult(status="unsubscribed", lead_id=message.lead_id)


async def remove_preview(session: AsyncSession, lead: BusinessLead) -> str:
    """Honour a "remove this preview" request from the preview page: stop all outreach to the business and take its
    preview down (the engine's copy at once, the public copy at the next scheduler tick). Idempotent; does not commit.

    Returns "removed", "already", or "customer" (a paying customer's site is not removed from a public link: the
    page tells them to get in touch). Anyone with the link can make this request; it only ever stops contact.
    Regression: there was no way for a business to have its preview taken down."""
    if lead.state == LeadState.CLOSED:
        return "customer"
    event = ConversionEvent(lead_id=lead.id, campaign_id=lead.campaign_id, kind=ConversionKind.OPT_OUT,
                            source="preview_removal", external_id=f"remove_preview:{lead.id}",
                            intent=ReplyIntent.OPT_OUT.value, payload={})
    if not await _claim_event(session, event):
        return "already"
    await guards.suppress(session, SuppressionKind.LEAD, lead.id, "preview_removal")
    await cancel_pending(session, lead.id, reason="opted_out")
    await _disqualify(session, lead, ReasonCode.OPTED_OUT, {"event": event.external_id})
    return "removed"


__all__ = [
    "DSN_SENDER", "InboundReply", "ReplyResult", "SIGNATURE_HEADER", "UnsubscribeResult", "concerns_outreach",
    "fetch_resend_received",
    "handle_reply", "is_dsn_sender", "parse_reply_payload", "process_reply", "remove_preview", "sign_generic",
    "unsubscribe", "verify_reply_signature", "verify_svix",
]
