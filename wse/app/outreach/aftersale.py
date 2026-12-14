"""After a sale: the welcome email to a paying customer and the "delivered" marker.

When a payment is recorded (:func:`wse.app.outreach.payments.handle_stripe_event`), :func:`queue_welcome` queues one
welcome email for the lead (idempotency key ``welcome:<lead id>``, variant :data:`WELCOME_VARIANT`). It says the
website is being prepared and asks the customer to reply with the domain they want and any changes; it promises no
timeline or result. It is an ordinary outreach message for every gate: DRY_RUN aware (recorded as a dry run while
DRY_RUN is on or the campaign is a dry run), QUEUED for approval when REQUIRE_APPROVAL is on, sent by the scheduler
inside the send window and the daily cap, never to a suppressed address, and with the same footer (operator
identity, postal address, signed unsubscribe link) every live email carries. Unlike a pitch it is meant for a CLOSED
lead, so the send path checks that a payment exists instead of the pitch states, and it never moves the lead.

:func:`mark_delivered` records the owner's "website delivered" (a DELIVERED conversion, ``external_id
"delivered:<lead id>"``, so it is idempotent); until then the dashboard keeps a "New customer: deliver their
website" item open (:func:`delivered_lead_ids`).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..enrich import normalize_email
from ..models import (
    BusinessLead,
    Campaign,
    Channel,
    ConversionEvent,
    ConversionKind,
    OutreachMessage,
    OutreachStatus,
    SuppressionKind,
    new_id,
    utcnow,
)
from ..settings import Settings
from . import guards
from .errors import ConfigError
from .orchestrator import latest_preview
from .templates import EMAIL_FOOTER, VARIANT_WELCOME, RenderedMessage, clean, operator_fields, preview_url_for
from .tokens import unsubscribe_url

WELCOME_VARIANT = VARIANT_WELCOME
WELCOME_SUBJECT = "Your new website: next steps"
WELCOME_BODY = (
    "Hi,\n\n"
    "Thank you for your payment. We have started preparing the website for {business_name}.\n\n"
    "To get it right, please reply to this email with:\n"
    "1. The web address (domain) you would like, or the one you already own.\n"
    "2. Any changes you want to the text, photos, services or opening hours shown on the preview:\n"
    "{preview_url}\n\n"
    "We read every reply and will get back to you personally.\n\n"
    "Thanks,\n{sender_name}\n"
)


def welcome_key(lead_id: str) -> str:
    return f"welcome:{lead_id}"


def render_welcome(lead: BusinessLead, preview_url: str, settings: Settings, *,
                   unsubscribe_link: str) -> RenderedMessage:
    fields = {"business_name": clean(lead.name) or "your business", "preview_url": preview_url,
              **operator_fields(settings)}
    body = WELCOME_BODY.format_map(fields) + EMAIL_FOOTER.format_map({**fields, "unsubscribe_url": unsubscribe_link})
    return RenderedMessage(subject=WELCOME_SUBJECT, body=body, variant=WELCOME_VARIANT)


async def has_payment(session: AsyncSession, lead_id: str) -> bool:
    stmt = select(ConversionEvent.id).where(ConversionEvent.lead_id == lead_id,
                                            ConversionEvent.kind == ConversionKind.PAYMENT).limit(1)
    return await session.scalar(stmt) is not None


async def queue_welcome(session: AsyncSession, lead: BusinessLead, settings: Settings, *,
                        customer_email: str | None = None, now: datetime | None = None) -> OutreachMessage | None:
    """Queue the welcome email for a lead that paid (idempotent; does not commit). The address is the lead's own
    email, else the one the customer gave at checkout; None when there is none or it is suppressed."""
    now = now or utcnow()
    key = welcome_key(lead.id)
    existing = await session.scalar(select(OutreachMessage).where(OutreachMessage.idempotency_key == key))
    if existing is not None:
        return existing
    # Regression: when the lead's own address was suppressed (an old opt-out or bounce), the welcome was dropped even
    # though the customer gave another address at checkout, and the owner was told there was no email for them.
    address: str | None = None
    for candidate in dict.fromkeys(filter(None, (normalize_email(lead.email or ""),
                                                  normalize_email(customer_email or "")))):
        # A paying customer's own welcome: an opt-out from an earlier campaign's pitch does not cancel it.
        hit = await guards.suppression_hit(session, lead_id=lead.id, email=candidate, siblings=False)
        if hit == SuppressionKind.LEAD:
            return None  # the business asked not to be contacted at all
        if hit is None or hit == SuppressionKind.DOMAIN:
            address = candidate
            break
    if address is None:
        return None
    campaign = await session.get(Campaign, lead.campaign_id)
    dry_run = settings.dry_run or (campaign is not None and campaign.dry_run)
    message_id = new_id()
    try:
        link = unsubscribe_url(message_id, settings, allow_unsigned=dry_run)
    except ConfigError:
        link = unsubscribe_url(message_id, settings, allow_unsigned=True)  # a live send blocks it until signed
    preview = await latest_preview(session, lead.id)
    rendered = render_welcome(lead, preview_url_for(lead, preview, settings), settings, unsubscribe_link=link)
    message = OutreachMessage(
        id=message_id, lead_id=lead.id, campaign_id=lead.campaign_id, channel=Channel.EMAIL, to_address=address,
        subject=rendered.subject, body=rendered.body, variant=WELCOME_VARIANT, touch=1,
        status=OutreachStatus.QUEUED if settings.require_approval else OutreachStatus.APPROVED,
        dry_run=dry_run, idempotency_key=key, scheduled_at=now)
    try:
        async with session.begin_nested():
            session.add(message)
    except IntegrityError:
        return await session.scalar(select(OutreachMessage).where(OutreachMessage.idempotency_key == key))
    return message


def delivered_key(lead_id: str) -> str:
    return f"delivered:{lead_id}"


async def mark_delivered(session: AsyncSession, lead: BusinessLead, *, note: str | None = None,
                         now: datetime | None = None) -> bool:
    """Record that the customer's website was delivered; False when it already was. Does not commit."""
    key = delivered_key(lead.id)
    if await session.scalar(select(ConversionEvent.id).where(ConversionEvent.external_id == key)) is not None:
        return False
    payload: dict[str, Any] = {"note": note.strip()[:1000]} if note and note.strip() else {}
    try:
        async with session.begin_nested():
            session.add(ConversionEvent(lead_id=lead.id, campaign_id=lead.campaign_id, kind=ConversionKind.DELIVERED,
                                        source="dashboard", external_id=key, payload=payload,
                                        created_at=now or utcnow()))
    except IntegrityError:
        return False
    return True


async def delivered_lead_ids(session: AsyncSession) -> set[str]:
    """Leads whose website the owner marked delivered."""
    rows = await session.scalars(select(ConversionEvent.lead_id).where(
        ConversionEvent.kind == ConversionKind.DELIVERED, ConversionEvent.lead_id.is_not(None)))
    return {lead_id for lead_id in rows if lead_id}


__all__ = ["WELCOME_VARIANT", "delivered_key", "delivered_lead_ids", "has_payment", "mark_delivered",
           "queue_welcome", "render_welcome", "welcome_key"]
