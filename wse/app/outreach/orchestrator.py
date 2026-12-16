"""Outreach orchestration: queue -> approve -> send (dry run or live) -> follow-ups.

* :func:`queue_outreach` moves ENRICHED -> OUTREACH_QUEUED and stores one rendered message per
  lead/channel/touch (``idempotency_key``), QUEUED for review or APPROVED when REQUIRE_APPROVAL is off.
* :func:`send_due` sends approved, due messages. DRY_RUN: status SENT_DRY_RUN through a recording channel;
  nothing leaves the machine and no provider is called. Live: operator identity, send window, suppression,
  CAN-SPAM content, signed unsubscribe link, public https links, deliverable address, dedupe and SMS consent
  are re-checked before every message. A daily cap with a warm-up ramp applies in both modes and is enforced
  atomically by the claim itself, so concurrent runs never exceed it. OUTREACH_QUEUED -> PITCHED on the first
  send; a follow-up is the PITCHED self-loop.
* :func:`schedule_followups` drafts touch 2 after N days unless the lead replied, opted out, bounced or paid.

Only the enriched, normalized address is ever used (:func:`wse.app.enrich.normalize_email`); junk values in
``lead.email`` are ignored. Logging carries counts only, never addresses or business names.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import Select, func, or_, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..enrich import normalize_email
from ..models import (
    BusinessLead,
    Channel,
    ConversionEvent,
    ConversionKind,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    SuppressionKind,
    VerificationEvidence,
    new_id,
    utcnow,
)
from ..selftest import real_leads, test_lead_ids
from ..settings import Settings
from ..states import InvalidTransition, LeadState, ReasonCode, can_transition, transition
from . import guards, reputation
from .channels import DryRunChannel, OutboundMessage, OutreachChannel, build_channels, e164
from .errors import ChannelError, OutreachNotEligible
from .templates import LAST_TOUCH, VARIANT_WELCOME, RenderedMessage, pitch_context, render, render_email
from .tokens import LINK_TOKEN, unsubscribe_url

log = logging.getLogger("wse.app.outreach")

FOLLOWUP_AFTER_DAYS = 4  # the engine's first follow-up interval (wse.config DEFAULT_SETTINGS outreach.followups_days)
#: Days after the previous touch that each follow-up goes out: touch 2 on day 4, touch 3 (the last) on day 10.
FOLLOWUP_GAP_DAYS: dict[int, int] = {2: FOLLOWUP_AFTER_DAYS, 3: 6}
MAX_TOUCHES = LAST_TOUCH
#: Warm-up ramp: day 1 allows WARMUP_START sends, each later day WARMUP_STEP more, never above DAILY_SEND_CAP.
WARMUP_START = 5
WARMUP_STEP = 5
#: Conversion kinds after which no follow-up is ever sent.
STOP_EVENT_KINDS = (ConversionKind.REPLY, ConversionKind.OPT_OUT, ConversionKind.BOUNCE, ConversionKind.PAYMENT,
                    ConversionKind.PAYMENT_PENDING)
#: Prefix of ``OutreachMessage.error`` for a message whose provider call may have been accepted (FAILED, never
#: retried automatically; an operator decides).
DELIVERY_UNKNOWN = guards.DELIVERY_UNKNOWN
#: PostgreSQL transaction-level advisory lock key that serializes send claims (cap reservation).
SEND_CLAIM_LOCK_KEY = 0x57534553454E44  # "WSESEND"
#: Idempotency-key suffix of a live message whose plain key is already held by a dry-run rehearsal of the same
#: lead/channel/touch (a dry run never consumes the live sequence).
LIVE_KEY_SUFFIX = ":live"
#: A claim (APPROVED with ``sent_at``) older than this belongs to a send that was interrupted (process killed or
#: cancelled mid-send): :func:`release_stale_claims` settles it.
STALE_CLAIM_AFTER = timedelta(minutes=15)
INTERRUPTED = "the send was interrupted before the provider answered"
#: A live first touch whose newest website-check evidence is older than this is held and its lead re-checked
#: before anything is sent: the pitch's website claim must be current, not weeks old (a practice backlog).
STALE_VERDICT_AFTER = timedelta(days=21)
#: ``OutreachMessage.error`` of a live first touch made from a practice (DRY_RUN) backlog: only the owner's own
#: approval sends it (the pitch's and autopilot's automatic approval skip it), so going live never turns the
#: whole practice backlog into live pitches at once.
PRACTICE_BACKLOG = "practice backlog: approve to send it live"
STALE_VERDICT_NOTE = "website check older than 21 days; re-checking before a live first pitch"
DRY_RUN_RENDERED = "rendered during DRY_RUN (a live pitch re-renders it before any live send)"


@dataclass
class SendReport:
    """Aggregate outcome of one :func:`send_due` run (no addresses or names).

    ``sent_today_before``: messages that counted against today's cap when the run started (sent, claimed and in
    flight, or, live, attempted and failed). ``delivery_unknown``: messages marked FAILED because the provider
    may have accepted them (also counted in ``failed``)."""

    mode: str
    cap: int = 0
    sent_today_before: int = 0
    sent: int = 0
    sent_dry_run: int = 0
    cancelled: int = 0
    blocked: int = 0
    failed: int = 0
    delivery_unknown: int = 0
    deferred: int = 0
    needs_approval: int = 0
    problems: list[str] = field(default_factory=list)
    sent_ids: list[str] = field(default_factory=list)

    def note(self, problem: str) -> None:
        if problem not in self.problems:
            self.problems.append(problem)


def idempotency_key(lead_id: str, channel: Channel, touch: int) -> str:
    return f"outreach:{lead_id}:{Channel(channel).value}:{touch}"


async def sequence_key(session: AsyncSession, lead_id: str, channel: Channel, touch: int, *,
                       dry_run: bool) -> str | None:
    """The idempotency key for a new message of this lead/channel/touch in this mode, or None when this mode
    already has one. Dry run and live keep separate sequences: a live message whose plain key is held by a dry-run
    rehearsal gets :data:`LIVE_KEY_SUFFIX`; a dry-run message is never drafted over live history."""
    base = idempotency_key(lead_id, channel, touch)
    holder = await session.scalar(select(OutreachMessage.dry_run).where(OutreachMessage.idempotency_key == base))
    if holder is None:
        return base
    if dry_run or not holder:
        return None
    alt = base + LIVE_KEY_SUFFIX
    taken = await session.scalar(select(OutreachMessage.id).where(OutreachMessage.idempotency_key == alt))
    return None if taken is not None else alt


async def live_contact_made(session: AsyncSession, lead_id: str, *, exclude: str | None = None) -> bool:
    """True when a live message of this lead was sent, attempted or claimed (a real contact may have happened)."""
    stmt = select(OutreachMessage.id).where(OutreachMessage.lead_id == lead_id, OutreachMessage.dry_run.is_(False),
                                            OutreachMessage.sent_at.is_not(None))
    if exclude is not None:
        stmt = stmt.where(OutreachMessage.id != exclude)
    return await session.scalar(stmt.limit(1)) is not None


def warmup_cap(daily_cap: int, day_index: int) -> int:
    """Sends allowed on day ``day_index`` (0 = the day of the first send in this mode)."""
    return max(0, min(daily_cap, WARMUP_START + WARMUP_STEP * max(day_index, 0)))


def _rowcount(result: Any) -> int:
    return int(cast("CursorResult[Any]", result).rowcount)


async def latest_preview(session: AsyncSession, lead_id: str) -> PreviewSite | None:
    """The newest QA-passed preview of a lead."""
    stmt = (select(PreviewSite).where(PreviewSite.lead_id == lead_id, PreviewSite.qa_passed.is_(True))
            .order_by(PreviewSite.version.desc()).limit(1))
    return cast("PreviewSite | None", await session.scalar(stmt))


async def _evidence(session: AsyncSession, lead_id: str) -> list[VerificationEvidence]:
    return list(await session.scalars(select(VerificationEvidence).where(VerificationEvidence.lead_id == lead_id)))


async def has_stop_event(session: AsyncSession, lead_id: str) -> bool:
    stmt = select(ConversionEvent.id).where(ConversionEvent.lead_id == lead_id,
                                            ConversionEvent.kind.in_(STOP_EVENT_KINDS)).limit(1)
    return await session.scalar(stmt) is not None


def reverify_pending(lead: BusinessLead) -> bool:
    """True while discovery's re-verification flag is on the lead: a new directory or social listing withdrew its
    "no website" claim (discovery sets ``provenance["reverify"]`` together with ``website_status`` UNRESOLVED) and
    no re-check has confirmed it yet (the pipeline's re-check removes the flag). Such a lead is never queued or
    sent."""
    return bool((lead.provenance or {}).get("reverify"))


async def verdict_age(session: AsyncSession, lead: BusinessLead, now: datetime) -> timedelta:
    """How old the lead's website verdict is: the newest verification evidence (or the lead's creation when it
    has none, such as a lead entered by hand)."""
    newest = await session.scalar(select(func.max(VerificationEvidence.created_at))
                                  .where(VerificationEvidence.lead_id == lead.id))
    when = newest or lead.created_at
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return now - when


def flag_stale_verdict(lead: BusinessLead, now: datetime) -> None:
    """Put the lead's website claim up for re-checking (the pipeline's re-verification step clears the flag)."""
    lead.provenance = {**(lead.provenance or {}),
                       "reverify": {"reason": "stale_verdict", "previous_website_status": str(lead.website_status),
                                    "at": now.isoformat()}}


def _email_address(lead: BusinessLead) -> str | None:
    """The lead's usable email: syntax-checked and never a no-reply, placeholder, file-name or directory value."""
    return normalize_email(lead.email or "")


async def _auto_channel(session: AsyncSession, lead: BusinessLead) -> Channel | None:
    if _email_address(lead):
        return Channel.EMAIL
    phone = e164(lead.phone)
    if phone and await guards.sms_consent(session, lead, phone):
        return Channel.SMS
    return None


def _address(lead: BusinessLead, channel: Channel) -> str | None:
    return _email_address(lead) if channel == Channel.EMAIL else e164(lead.phone)


async def _first_touch(session: AsyncSession, lead: BusinessLead, chosen: Channel, settings: Settings,
                       message_id: str) -> tuple[str, RenderedMessage]:
    """The address and rendered first touch for ``lead`` on ``chosen``, after the contact checks (SMS consent,
    suppression, sequence dedupe, preview, content). A suppressed address or a duplicate sequence moves the lead
    to DISQUALIFIED in the session before :class:`OutreachNotEligible` is raised."""
    address = _address(lead, chosen)
    if address is None:
        raise OutreachNotEligible("no_address")
    outside = guards.jurisdiction_problem(lead)
    if outside:
        raise OutreachNotEligible("jurisdiction", outside)
    if chosen == Channel.SMS and not await guards.sms_consent(session, lead, address):
        raise OutreachNotEligible("sms_consent_required", "SMS only after the contact opted in or texted first")
    hit = await guards.suppression_hit(session, lead_id=lead.id, email=address if chosen == Channel.EMAIL else None,
                                       phone=address if chosen == Channel.SMS else None)
    if hit == SuppressionKind.DOMAIN:
        raise OutreachNotEligible("suppressed_domain", "the address's domain is suppressed; held for review")
    if hit is not None:
        await transition(session, lead, LeadState.DISQUALIFIED, ReasonCode.SUPPRESSED,
                         detail={"suppression": hit.value})
        raise OutreachNotEligible("suppressed")
    conflict = await guards.active_sequence_conflict(session, lead, address, chosen, live_only=not settings.dry_run)
    if conflict == "domain":
        raise OutreachNotEligible("duplicate_domain",
                                  "another lead has a sequence to this business domain; held for review")
    if conflict is not None:
        await transition(session, lead, LeadState.DISQUALIFIED, ReasonCode.DUPLICATE,
                         detail={"duplicate_sequence": True, "channel": chosen.value, "match": conflict})
        raise OutreachNotEligible("duplicate_sequence", "another campaign already contacted this business"
                                  if conflict == "business" else "another lead already has a sequence to this address")
    preview = await latest_preview(session, lead.id)
    if preview is None:
        raise OutreachNotEligible("no_preview", "no QA-passed preview for this lead")
    ctx = pitch_context(lead, preview, settings,
                        no_site_verified=guards.has_independent_absence_check(lead, await _evidence(session, lead.id)))
    unsub = unsubscribe_url(message_id, settings, allow_unsigned=settings.dry_run) if chosen == Channel.EMAIL else ""
    rendered = render(ctx, settings, chosen, touch=1, unsubscribe_url=unsub)
    problems = guards.message_problems(rendered.subject, rendered.body, chosen, names=[lead.name, ctx.business_name])
    if problems:
        raise OutreachNotEligible("compliance", "; ".join(problems))
    return address, rendered


async def queue_after_rehearsal(session: AsyncSession, lead: BusinessLead, settings: Settings, *,
                                now: datetime | None = None) -> OutreachMessage:
    """Queue a live first touch for a lead whose only outreach so far was a dry-run rehearsal (the rehearsal's
    recorded send moved it to PITCHED). The lead stays PITCHED; the live send records PITCHED -> PITCHED (SENT).
    Idempotent (one live first touch per lead, key :data:`LIVE_KEY_SUFFIX` when the plain key belongs to the
    rehearsal). Does not commit.

    Raises :class:`OutreachNotEligible`: ``live_only`` (DRY_RUN settings), ``state``, ``reverify_pending``,
    ``contacted`` (a live message was already sent or attempted), ``stopped`` (replied, opted out, bounced or
    paid), ``no_channel`` and the contact checks of :func:`queue_outreach`.
    """
    if settings.dry_run:
        raise OutreachNotEligible("live_only", "a dry run never queues live messages")
    now = now or utcnow()
    await session.refresh(lead)
    existing = await session.scalar(select(OutreachMessage).where(
        OutreachMessage.lead_id == lead.id, OutreachMessage.touch == 1, OutreachMessage.dry_run.is_(False),
        OutreachMessage.channel != Channel.CALL).limit(1))
    if existing is not None:
        return existing
    if lead.state != LeadState.PITCHED:
        raise OutreachNotEligible("state", f"lead is {lead.state}, expected PITCHED after a dry-run rehearsal")
    if reverify_pending(lead):
        raise OutreachNotEligible("reverify_pending", "a new listing withdrew the website claim; re-check first")
    if await live_contact_made(session, lead.id):
        raise OutreachNotEligible("contacted", "a live message was already sent to this lead")
    if await has_stop_event(session, lead.id):
        raise OutreachNotEligible("stopped", "the lead replied, opted out, bounced or paid")
    chosen = await _auto_channel(session, lead)
    if chosen is None:
        raise OutreachNotEligible("no_channel", "no email address, and SMS needs recorded consent")
    key = await sequence_key(session, lead.id, chosen, 1, dry_run=False)
    if key is None:
        raise OutreachNotEligible("concurrent_update", "a live first touch exists already")
    message_id = new_id()
    address, rendered = await _first_touch(session, lead, chosen, settings, message_id)
    message = OutreachMessage(
        id=message_id, lead_id=lead.id, campaign_id=lead.campaign_id, channel=chosen, to_address=address,
        subject=rendered.subject, body=rendered.body, variant=rendered.variant, touch=1,
        status=OutreachStatus.QUEUED, error=PRACTICE_BACKLOG,  # the owner approves a practice backlog
        dry_run=False, idempotency_key=key, scheduled_at=now)
    try:
        async with session.begin_nested():
            session.add(message)
    except IntegrityError:
        found = await session.scalar(select(OutreachMessage).where(OutreachMessage.idempotency_key == key))
        if found is None:
            raise
        return found
    return message


async def queue_outreach(session: AsyncSession, lead: BusinessLead, settings: Settings, *,
                         channel: Channel | None = None, now: datetime | None = None) -> OutreachMessage:
    """Queue the first touch for an ENRICHED lead and move it to OUTREACH_QUEUED. Does not commit.

    Idempotent per lead/channel/touch: a repeat returns the stored message. Raises
    :class:`OutreachNotEligible` (``reason``: state, no_contact, no_channel, no_address, sms_consent_required,
    suppressed, suppressed_domain, duplicate_sequence, duplicate_domain, no_preview, compliance,
    concurrent_update). For ``suppressed`` (the lead, address or phone itself) and ``duplicate_sequence`` (the
    same address) the lead is moved to DISQUALIFIED (SUPPRESSED / DUPLICATE) in the session first. A match on
    the email *domain* only (``suppressed_domain``, ``duplicate_domain``) holds the lead unchanged for review:
    domain matches apply only to a domain evidenced as the business's own (:func:`guards.business_email_domain`).
    Raises :class:`~wse.app.outreach.tokens.MissingSecretError` in live mode without REPLY_WEBHOOK_SECRET.
    """
    now = now or utcnow()
    await session.refresh(lead)
    chosen = Channel(channel) if channel is not None else await _auto_channel(session, lead)
    if chosen is None:
        raise OutreachNotEligible("no_channel", "no email address, and SMS needs recorded consent")
    key = idempotency_key(lead.id, chosen, 1)
    existing = await session.scalar(select(OutreachMessage).where(OutreachMessage.idempotency_key == key))
    if existing is not None:
        return existing
    if lead.state != LeadState.ENRICHED:
        raise OutreachNotEligible("state", f"lead is {lead.state}, expected ENRICHED")
    if reverify_pending(lead):
        raise OutreachNotEligible("reverify_pending", "a new listing withdrew the website claim; re-check first")
    if lead.reason_code == ReasonCode.NO_CONTACT:
        raise OutreachNotEligible("no_contact")
    message_id = new_id()
    address, rendered = await _first_touch(session, lead, chosen, settings, message_id)
    moved = await transition(session, lead, LeadState.OUTREACH_QUEUED, ReasonCode.QUEUED,
                             detail={"message_id": message_id, "channel": chosen.value, "variant": rendered.variant})
    if not moved:
        existing = await session.scalar(select(OutreachMessage).where(OutreachMessage.idempotency_key == key))
        if existing is not None:
            return existing
        raise OutreachNotEligible("concurrent_update", "the lead changed while queueing; retry")
    message = OutreachMessage(
        id=message_id, lead_id=lead.id, campaign_id=lead.campaign_id, channel=chosen, to_address=address,
        subject=rendered.subject, body=rendered.body, variant=rendered.variant, touch=1,
        status=OutreachStatus.QUEUED if settings.require_approval else OutreachStatus.APPROVED,
        dry_run=settings.dry_run, idempotency_key=key, scheduled_at=now)
    try:
        async with session.begin_nested():
            session.add(message)
    except IntegrityError:
        existing = await session.scalar(select(OutreachMessage).where(OutreachMessage.idempotency_key == key))
        if existing is None:
            raise
        return existing
    return message


async def approve(session: AsyncSession, message_ids: Iterable[str]) -> int:
    """QUEUED -> APPROVED for the given ids; returns how many changed. Does not commit.

    Manual call tasks (channel ``call``) are never approved: nothing sends them, the operator records the outcome.
    """
    ids = list(dict.fromkeys(message_ids))
    if not ids:
        return 0
    result = await session.execute(
        update(OutreachMessage).where(OutreachMessage.id.in_(ids), OutreachMessage.status == OutreachStatus.QUEUED,
                                      OutreachMessage.channel != Channel.CALL)
        .values(status=OutreachStatus.APPROVED))
    return _rowcount(result)


def not_welcome() -> Any:
    """SQL condition: the message is not the after-sale welcome email (a pitch, follow-up, SMS or call task)."""
    return or_(OutreachMessage.variant.is_(None), OutreachMessage.variant != VARIANT_WELCOME)


async def cancel_pending(session: AsyncSession, lead_id: str, *, reason: str, min_touch: int = 1) -> int:
    """Cancel unsent QUEUED/APPROVED pitch messages of a lead (touch >= ``min_touch``). Does not commit.

    The after-sale welcome email is left alone (a payment cancels the pitches, not the welcome); its send still
    checks suppression, so an opt-out stops it too."""
    result = await session.execute(
        update(OutreachMessage).where(
            OutreachMessage.lead_id == lead_id, OutreachMessage.status.in_(guards.PENDING_STATUSES),
            OutreachMessage.sent_at.is_(None), OutreachMessage.touch >= min_touch, not_welcome())
        .values(status=OutreachStatus.CANCELLED, error=reason[:500]).execution_options(synchronize_session=False))
    return _rowcount(result)


async def rerender(session: AsyncSession, message_id: str, settings: Settings, *,
                   now: datetime | None = None) -> OutreachMessage:
    """Re-render an unsent QUEUED/APPROVED/BLOCKED message in place with the current settings (operator identity,
    signed unsubscribe link, preview URL), for example after a live gate blocked it. Keeps its id and
    idempotency key; the status becomes QUEUED (or APPROVED when REQUIRE_APPROVAL is off; a practice first touch
    made live always waits for approval, marked PRACTICE_BACKLOG). Does not commit.
    Raises :class:`OutreachNotEligible` (missing, not_pending, state, suppressed, compliance)."""
    now = now or utcnow()
    message = await session.get(OutreachMessage, message_id, populate_existing=True)
    if message is None:
        raise OutreachNotEligible("missing")
    rerenderable = (OutreachStatus.QUEUED, OutreachStatus.APPROVED, OutreachStatus.BLOCKED)
    if message.sent_at is not None or message.status not in rerenderable:
        raise OutreachNotEligible("not_pending", f"message is {message.status}")
    lead = await session.get(BusinessLead, message.lead_id, populate_existing=True)
    # A first touch is normally rendered for an OUTREACH_QUEUED lead; a live first touch after a dry-run
    # rehearsal belongs to a lead the rehearsal already moved to PITCHED.
    expected = (LeadState.OUTREACH_QUEUED, LeadState.PITCHED) if message.touch == 1 else (LeadState.PITCHED,)
    if lead is None or lead.state not in expected:
        raise OutreachNotEligible("state", f"lead is not {' or '.join(str(s) for s in expected)}")
    channel = Channel(message.channel)
    hit = await guards.suppression_hit(session, lead_id=lead.id,
                                       email=message.to_address if channel == Channel.EMAIL else None,
                                       phone=message.to_address if channel == Channel.SMS else None)
    if hit is not None:
        raise OutreachNotEligible("suppressed")
    preview = await latest_preview(session, lead.id)
    verified = message.touch == 1 and guards.has_independent_absence_check(lead, await _evidence(session, lead.id))
    ctx = pitch_context(lead, preview, settings, no_site_verified=verified)
    unsub = (unsubscribe_url(message.id, settings, allow_unsigned=settings.dry_run)
             if channel == Channel.EMAIL else "")
    rendered = render(ctx, settings, channel, touch=message.touch, unsubscribe_url=unsub)
    problems = guards.message_problems(rendered.subject, rendered.body, channel, names=[lead.name, ctx.business_name])
    if problems:
        raise OutreachNotEligible("compliance", "; ".join(problems))
    message.subject = rendered.subject
    message.body = rendered.body
    message.variant = rendered.variant
    backlog = bool(message.dry_run) and not settings.dry_run and message.touch == 1
    message.status = (OutreachStatus.QUEUED if settings.require_approval or backlog else OutreachStatus.APPROVED)
    message.dry_run = settings.dry_run
    message.error = PRACTICE_BACKLOG if backlog else None
    message.scheduled_at = now
    await session.flush()
    return message


async def resolve_unknown_delivery(session: AsyncSession, message_id: str, *, delivered: bool,
                                   now: datetime | None = None) -> OutreachMessage:
    """The operator's answer for a FAILED message whose delivery is unknown (error prefix :data:`DELIVERY_UNKNOWN`).

    ``delivered=True``: the provider did deliver it; the message becomes SENT and the lead moves to PITCHED (as a
    send would have done). ``delivered=False``: it never arrived; the message goes back to QUEUED (claim released)
    and needs a fresh approval before it is sent again. Raises ``LookupError`` (unknown id) or
    :class:`OutreachNotEligible` (``not_unknown``). Does not commit.
    """
    now = now or utcnow()
    message = await session.get(OutreachMessage, message_id, populate_existing=True)
    if message is None:
        raise LookupError(message_id)
    if message.status != OutreachStatus.FAILED or not (message.error or "").startswith(DELIVERY_UNKNOWN):
        raise OutreachNotEligible("not_unknown", "only FAILED messages with an unknown delivery can be resolved")
    guard = (OutreachMessage.id == message_id, OutreachMessage.status == OutreachStatus.FAILED,
             OutreachMessage.error.like(DELIVERY_UNKNOWN + "%"))
    if delivered:
        values: dict[str, Any] = {"status": OutreachStatus.SENT, "error": "delivery confirmed by the operator",
                                  "sent_at": message.sent_at or now}
    else:
        values = {"status": OutreachStatus.QUEUED, "sent_at": None,
                  "error": "not delivered (confirmed by the operator); approve it to send again"}
    result = await session.execute(update(OutreachMessage).where(*guard).values(**values)
                                   .execution_options(synchronize_session=False))
    if _rowcount(result) != 1:
        raise OutreachNotEligible("not_unknown", "the message changed meanwhile")
    if delivered:
        lead = await session.get(BusinessLead, message.lead_id, populate_existing=True)
        if lead is not None and lead.state in (LeadState.OUTREACH_QUEUED, LeadState.PITCHED):
            reason = ReasonCode.SENT if message.touch == 1 else ReasonCode.FOLLOW_UP
            await transition(session, lead, LeadState.PITCHED, reason,
                             detail={"message_id": message_id, "touch": message.touch, "resolved": "delivered"})
    await session.refresh(message)
    return message


async def schedule_followups(session: AsyncSession, settings: Settings, *, now: datetime | None = None,
                             after_days: int | None = None, max_touches: int = MAX_TOUCHES
                             ) -> list[OutreachMessage]:
    """Draft the next email touch for PITCHED leads whose last touch went out long enough ago
    (:data:`FOLLOWUP_GAP_DAYS`, or ``after_days`` for every touch), unless they replied, opted out, bounced, paid or
    are suppressed. Only sends in the current mode count. Does not commit."""
    now = now or utcnow()
    sent_status = OutreachStatus.SENT_DRY_RUN if settings.dry_run else OutreachStatus.SENT

    def gap(touch: int) -> int:
        return after_days if after_days is not None else FOLLOWUP_GAP_DAYS.get(touch, max(FOLLOWUP_GAP_DAYS.values()))

    cutoff = now - timedelta(days=min((gap(t) for t in range(2, max_touches + 1)), default=0))
    rows = await session.execute(
        select(OutreachMessage, BusinessLead, OutreachMessage.sent_at).join(
            BusinessLead, BusinessLead.id == OutreachMessage.lead_id).where(
            BusinessLead.state == LeadState.PITCHED, OutreachMessage.status == sent_status,
            OutreachMessage.channel == Channel.EMAIL, OutreachMessage.sent_at <= cutoff,
            OutreachMessage.touch < max_touches, real_leads()))
    # sent_at is read from the row: the send step claims with a bulk UPDATE, so a loaded object may still hold None.
    latest: dict[str, tuple[OutreachMessage, BusinessLead, datetime]] = {}
    for message, lead, sent_at in rows:
        if sent_at is None:  # excluded by the query; keeps the type exact
            continue
        if lead.id not in latest or message.touch > latest[lead.id][0].touch:
            latest[lead.id] = (message, lead, sent_at)
    created: list[OutreachMessage] = []
    for last, lead, sent_at in latest.values():
        touch = last.touch + 1
        if sent_at > now - timedelta(days=gap(touch)):
            continue
        key = await sequence_key(session, lead.id, Channel.EMAIL, touch, dry_run=settings.dry_run)
        if key is None:
            continue
        # A later touch stops drafting; in live mode only live history counts (a dry-run rehearsal's follow-up
        # is not real contact), in dry run any later message does.
        later_stmt = select(OutreachMessage.id).where(OutreachMessage.lead_id == lead.id,
                                                      OutreachMessage.touch > last.touch)
        if not settings.dry_run:
            later_stmt = later_stmt.where(OutreachMessage.dry_run.is_(False))
        later = await session.scalar(later_stmt.limit(1))
        if later is not None or await has_stop_event(session, lead.id):
            continue
        if await guards.suppression_hit(session, lead_id=lead.id, email=last.to_address) is not None:
            continue
        preview = await latest_preview(session, lead.id)
        ctx = pitch_context(lead, preview, settings, no_site_verified=False)
        message_id = new_id()
        rendered = render_email(ctx, settings, touch=touch,
                                unsubscribe_url=unsubscribe_url(message_id, settings, allow_unsigned=settings.dry_run))
        if guards.message_problems(rendered.subject, rendered.body, Channel.EMAIL,
                                   names=[lead.name, ctx.business_name]):
            continue
        message = OutreachMessage(
            id=message_id, lead_id=lead.id, campaign_id=lead.campaign_id, channel=Channel.EMAIL,
            to_address=last.to_address, subject=rendered.subject, body=rendered.body, variant=rendered.variant,
            touch=touch, status=OutreachStatus.QUEUED if settings.require_approval else OutreachStatus.APPROVED,
            dry_run=settings.dry_run, idempotency_key=key, scheduled_at=now)
        try:
            async with session.begin_nested():
                session.add(message)
        except IntegrityError:
            continue
        created.append(message)
    if created:
        log.info("follow-ups drafted: %d", len(created))
    return created


def _resolve_channels(settings: Settings, channel: OutreachChannel | Mapping[Channel, OutreachChannel] | None
                      ) -> dict[Channel, OutreachChannel]:
    if settings.dry_run:
        # Nothing leaves the machine in DRY_RUN: only a recording channel is ever used.
        dry = channel if isinstance(channel, DryRunChannel) else None
        if isinstance(channel, Mapping):
            dry = next((c for c in channel.values() if isinstance(c, DryRunChannel)), None)
        dry = dry or DryRunChannel()
        return {Channel.EMAIL: dry, Channel.SMS: dry}
    if channel is None:
        return build_channels(settings)
    if isinstance(channel, Mapping):
        return dict(channel)
    return {c: channel for c in channel.channels}


@dataclass(frozen=True, slots=True)
class _CapWindow:
    """Today's cap and the predicate of what counts against it (fixed for one run)."""

    cap: int
    day_start: datetime
    day_end: datetime
    live: bool

    def counted(self) -> Select[int]:
        """Rows that use a slot today: sent in this mode, claimed and still in flight (APPROVED with sent_at),
        and in live mode also attempts that failed (including unknown deliveries)."""
        other = aliased(OutreachMessage)
        statuses = [OutreachStatus.SENT if self.live else OutreachStatus.SENT_DRY_RUN, OutreachStatus.APPROVED]
        if self.live:
            statuses.append(OutreachStatus.FAILED)
        # Manual call tasks are made by the operator, not sent: they never use a send slot.
        return select(func.count()).select_from(other).where(
            other.sent_at >= self.day_start, other.sent_at < self.day_end, other.status.in_(statuses),
            other.channel != Channel.CALL)


async def _cap_today(session: AsyncSession, settings: Settings, live: bool, now: datetime) -> tuple[_CapWindow, int]:
    sent_status = OutreachStatus.SENT if live else OutreachStatus.SENT_DRY_RUN
    day_start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    first = await session.scalar(select(func.min(OutreachMessage.sent_at)).where(
        OutreachMessage.status == sent_status, OutreachMessage.channel != Channel.CALL))
    day_index = 0
    if isinstance(first, datetime):
        first_utc = first.replace(tzinfo=UTC) if first.tzinfo is None else first.astimezone(UTC)
        day_index = (day_start.date() - first_utc.date()).days
    window = _CapWindow(warmup_cap(settings.daily_send_cap, day_index), day_start, day_start + timedelta(days=1), live)
    used = await session.scalar(window.counted())
    return window, int(used or 0)


async def _claim(session: AsyncSession, message_id: str, now: datetime, window: _CapWindow) -> bool:
    """Claim an unsent APPROVED message (``sent_at = now``) only while today's cap has a free slot, in one
    conditional UPDATE. SQLite runs one writer at a time and a write always sees the latest commit; PostgreSQL
    serializes claims with a transaction-level advisory lock (each READ COMMITTED statement then sees the
    previous claim). Does not commit."""
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SEND_CLAIM_LOCK_KEY})
    result = await session.execute(
        update(OutreachMessage).where(OutreachMessage.id == message_id,
                                      OutreachMessage.status == OutreachStatus.APPROVED,
                                      OutreachMessage.sent_at.is_(None),
                                      window.counted().scalar_subquery() < window.cap)
        .values(sent_at=now).execution_options(synchronize_session=False))
    return _rowcount(result) == 1


async def _cas(session: AsyncSession, message_id: str, **values: Any) -> bool:
    """Update an unsent APPROVED message; False if another worker got there first."""
    result = await session.execute(
        update(OutreachMessage).where(OutreachMessage.id == message_id,
                                      OutreachMessage.status == OutreachStatus.APPROVED,
                                      OutreachMessage.sent_at.is_(None))
        .values(**values).execution_options(synchronize_session=False))
    return _rowcount(result) == 1


def _claimed(message_id: str) -> Any:
    return update(OutreachMessage).where(OutreachMessage.id == message_id,
                                         OutreachMessage.status == OutreachStatus.APPROVED,
                                         OutreachMessage.sent_at.is_not(None))


async def _settle_claim(session: AsyncSession, message_id: str, values: Mapping[str, Any]) -> None:
    """Update a claimed message from an exception handler. The write runs in its own task and session, shielded,
    so a second cancellation (or the caller tearing its session down) cannot interrupt it; errors are swallowed
    (:func:`release_stale_claims` settles anything left behind)."""
    bind = session.bind

    async def write() -> None:
        if bind is None:  # pragma: no cover - sessions from wse.app.db are always bound to an engine
            await session.execute(_claimed(message_id).values(**values).execution_options(synchronize_session=False))
            await session.commit()
            return
        async with AsyncSession(bind=bind) as own:
            await own.execute(_claimed(message_id).values(**values).execution_options(synchronize_session=False))
            await own.commit()

    task = asyncio.ensure_future(write())
    try:
        await asyncio.shield(task)
    except BaseException:  # noqa: BLE001 - the original exception is re-raised by the caller
        log.warning("could not settle an interrupted send now; the next scheduler tick will")


async def release_stale_claims(session: AsyncSession, *, now: datetime | None = None,
                               older_than: timedelta = STALE_CLAIM_AFTER) -> int:
    """Settle claims left by sends that never finished (process killed mid-send): a live message becomes FAILED
    with the :data:`DELIVERY_UNKNOWN` prefix (the operator checks the provider and resolves it), a dry-run claim is
    released. Returns how many changed. Does not commit."""
    cutoff = (now or utcnow()) - older_than
    stale = (OutreachMessage.status == OutreachStatus.APPROVED, OutreachMessage.sent_at.is_not(None),
             OutreachMessage.sent_at < cutoff, OutreachMessage.channel != Channel.CALL)
    live = await session.execute(
        update(OutreachMessage).where(*stale, OutreachMessage.dry_run.is_(False))
        .values(status=OutreachStatus.FAILED,
                error=f"{DELIVERY_UNKNOWN}: {INTERRUPTED} (stale claim); check the provider before re-sending")
        .execution_options(synchronize_session=False))
    dry = await session.execute(update(OutreachMessage).where(*stale, OutreachMessage.dry_run.is_(True))
                                .values(sent_at=None).execution_options(synchronize_session=False))
    count = _rowcount(live) + _rowcount(dry)
    if count:
        log.warning("settled %d interrupted send claim(s)", count)
    return count


def _outbound(message: OutreachMessage, settings: Settings) -> OutboundMessage:
    headers: dict[str, str] = {}
    channel = Channel(message.channel)
    if channel == Channel.EMAIL:
        match = next((m for m in LINK_TOKEN.finditer(message.body)), None)
        parts = []
        if match is not None:
            parts.append(f"<{settings.public_base_url}/u/{match['token']}>")
        if settings.operator_reply_email:
            parts.append(f"<mailto:{settings.operator_reply_email}?subject=unsubscribe>")
        if parts:
            headers["List-Unsubscribe"] = ", ".join(parts)
        if match is not None and settings.public_base_url.startswith("https://"):
            headers["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"  # RFC 8058
    return OutboundMessage(
        message_id=message.id, channel=channel, to=message.to_address, body=message.body, subject=message.subject,
        from_email=settings.operator_reply_email,
        from_name=settings.operator_sender_name or settings.operator_business_name,
        reply_to=settings.operator_reply_email, headers=headers, idempotency_key=message.idempotency_key)


async def _cancel_reason(session: AsyncSession, message: OutreachMessage, lead: BusinessLead | None,
                         hit: SuppressionKind | None) -> str | None:
    if lead is None:
        return "lead_missing"
    if hit is not None and hit != SuppressionKind.DOMAIN:  # a domain-only match blocks for review instead
        return "suppressed"
    if message.variant == VARIANT_WELCOME:
        # The after-sale welcome goes to a paying customer (any state the payment left the lead in).
        paid = await session.scalar(select(ConversionEvent.id).where(
            ConversionEvent.lead_id == lead.id, ConversionEvent.kind == ConversionKind.PAYMENT).limit(1))
        return None if paid is not None else "not_a_customer"
    if message.touch == 1:
        if lead.state == LeadState.OUTREACH_QUEUED:
            return None
        if lead.state == LeadState.PITCHED and not message.dry_run:
            # A live first touch after a dry-run rehearsal (which already moved the lead to PITCHED).
            if await live_contact_made(session, lead.id, exclude=message.id):
                return "already_contacted"
            return "replied_or_closed" if await has_stop_event(session, lead.id) else None
        return f"lead_state:{lead.state}"
    if lead.state != LeadState.PITCHED or await has_stop_event(session, lead.id):
        return "replied_or_closed"
    return None


async def send_due(session: AsyncSession, settings: Settings, *,
                   channel: OutreachChannel | Mapping[Channel, OutreachChannel] | None = None,
                   now: datetime | None = None, limit: int | None = None, campaign_id: str | None = None,
                   lead_ids: Collection[str] | None = None) -> SendReport:
    """Send APPROVED messages that are due, honouring DRY_RUN, the daily cap/warm-up and every compliance gate.

    ``channel`` injects a sender (or a per-channel mapping); in DRY_RUN anything but a
    :class:`~wse.app.outreach.channels.DryRunChannel` is ignored. Commits after each message, because a
    message is claimed (``sent_at`` set) in its own transaction before the provider call: a crash between
    claim and send can lose a message but never sends it twice. The claim reserves a cap slot atomically
    (claimed, in-flight messages count), so concurrent runs share one daily cap. A provider failure that may
    have delivered the message (``ChannelError.delivery_unknown``) marks it FAILED (error prefix
    :data:`DELIVERY_UNKNOWN`) and stops the run; it is never re-sent automatically.

    ``campaign_id`` and ``lead_ids`` limit the run to one campaign's (or these leads') messages; the daily cap
    stays global. Manual call tasks are never sent. A message whose lead awaits website re-verification (a new
    listing withdrew its "no website" claim) is held until the re-check confirms the claim.

    Dry run and live never mix: a dry run only records messages rendered for a dry run (``dry_run`` true), so it
    never uses up a live message; a live run never sends a message rendered during DRY_RUN as it is (it goes
    back to QUEUED for a fresh human approval, or, with REQUIRE_APPROVAL off, is BLOCKED until a live pitch
    re-renders it).
    """
    now = now or utcnow()
    live = not settings.dry_run
    report = SendReport(mode="live" if live else "dry_run")
    if live:
        identity = guards.operator_problems(settings)
        if identity:
            for problem in identity:
                report.note(problem)
            return report
        if not guards.in_send_window(now):
            report.note(guards.send_window_note())
            return report
    channels = _resolve_channels(settings, channel)
    window, report.sent_today_before = await _cap_today(session, settings, live, now)
    report.cap = window.cap
    budget = limit
    stmt = select(OutreachMessage.id).where(
        OutreachMessage.status == OutreachStatus.APPROVED, OutreachMessage.sent_at.is_(None),
        OutreachMessage.channel != Channel.CALL,
        or_(OutreachMessage.scheduled_at.is_(None), OutreachMessage.scheduled_at <= now))
    if not live:
        stmt = stmt.where(OutreachMessage.dry_run.is_(True))
    else:  # the owner's self-test business is never sent anything for real (wse.app.selftest)
        stmt = stmt.where(OutreachMessage.lead_id.not_in(test_lead_ids()))
        paused = await reputation.pause_reason(session, settings, now)
        if paused is not None:  # bounces or complaints ran high: only a paying customer's welcome email goes out
            report.note(paused)
            await session.commit()
            stmt = stmt.where(OutreachMessage.variant == VARIANT_WELCOME)
    if campaign_id is not None:
        stmt = stmt.where(OutreachMessage.campaign_id == campaign_id)
    if lead_ids is not None:
        stmt = stmt.where(OutreachMessage.lead_id.in_(sorted(set(lead_ids))))
    due = list(await session.scalars(
        stmt.order_by(OutreachMessage.touch, OutreachMessage.scheduled_at, OutreachMessage.created_at)))
    for index, message_id in enumerate(due):
        if report.sent_today_before >= window.cap or (budget is not None and budget <= 0):
            report.deferred += len(due) - index
            break
        outcome = await _send_one(session, settings, message_id, channels, now, live, report, window)
        if outcome == "sent" and budget is not None:
            budget -= 1
        elif outcome == "cap":
            report.note("daily send cap reached")
            report.deferred += len(due) - index
            break
        elif outcome == "stop":
            report.deferred += len(due) - index - 1
            break
    log.info("outreach send run (%s): sent=%d dry_run=%d cancelled=%d blocked=%d failed=%d deferred=%d",
             report.mode, report.sent, report.sent_dry_run, report.cancelled, report.blocked, report.failed,
             report.deferred)
    return report


async def _send_one(session: AsyncSession, settings: Settings, message_id: str,
                    channels: Mapping[Channel, OutreachChannel], now: datetime, live: bool, report: SendReport,
                    window: _CapWindow) -> str:
    message = await session.get(OutreachMessage, message_id, populate_existing=True)
    if message is None or message.status != OutreachStatus.APPROVED or message.sent_at is not None:
        return "skip"
    lead = await session.get(BusinessLead, message.lead_id, populate_existing=True)
    channel = Channel(message.channel)

    hit = await guards.suppression_hit(session, lead_id=message.lead_id,
                                       email=message.to_address if channel == Channel.EMAIL else None,
                                       phone=message.to_address if channel == Channel.SMS else None)
    reason = await _cancel_reason(session, message, lead, hit)
    if reason is not None:
        if await _cas(session, message.id, status=OutreachStatus.CANCELLED, error=reason):
            report.cancelled += 1
        if reason == "suppressed" and lead is not None:
            await cancel_pending(session, lead.id, reason="suppressed")
            if can_transition(lead.state, LeadState.DISQUALIFIED):
                await transition(session, lead, LeadState.DISQUALIFIED, ReasonCode.SUPPRESSED,
                                 detail={"message_id": message.id})
        await session.commit()
        return "cancelled"
    if lead is None:  # pragma: no cover - _cancel_reason returns "lead_missing" first
        return "skip"
    if reverify_pending(lead):
        # A new listing withdrew the lead's website claim: nothing is sent until the re-check confirms it.
        report.note("website re-verification pending; message held")
        report.deferred += 1
        return "skip"
    if (live and message.touch == 1 and message.variant != VARIANT_WELCOME
            and await verdict_age(session, lead, now) > STALE_VERDICT_AFTER):
        flag_stale_verdict(lead, now)
        await session.commit()
        report.note(STALE_VERDICT_NOTE)
        report.deferred += 1
        return "skip"

    # A message rendered (and possibly approved automatically) while DRY_RUN was on is never sent live as it is.
    if live and message.dry_run and settings.require_approval:
        # A live send needs a fresh human approval.
        if await _cas(session, message.id, status=OutreachStatus.QUEUED, dry_run=False,
                      error="queued during DRY_RUN; approve again for a live send"):
            report.needs_approval += 1
            report.note("messages queued during DRY_RUN need approval again before a live send")
        await session.commit()
        return "held"

    problems: list[str] = []
    if live and message.dry_run:
        # REQUIRE_APPROVAL is off, so nobody would look at it again: BLOCKED until a live pitch re-renders it
        # (with every other live problem listed, so the operator sees what to fix).
        problems.append(DRY_RUN_RENDERED)
    if hit == SuppressionKind.DOMAIN:
        problems.append("the address's domain is suppressed (held for review)")
    if channel == Channel.SMS and not await guards.sms_consent(session, lead, message.to_address):
        problems.append("no recorded SMS consent (TCPA)")
    welcome = message.variant == VARIANT_WELCOME
    if live:
        problems += guards.live_send_problems(message, settings, names=[lead.name])
        outside = None if welcome else guards.jurisdiction_problem(lead)  # a customer's welcome is transactional
        if outside:
            problems.append(outside)
        if message.touch == 1 and not welcome and await guards.active_sequence_conflict(
                session, lead, message.to_address, channel, live_only=True):
            problems.append("another live sequence exists for this business, address or business domain")
    if problems:
        if await _cas(session, message.id, status=OutreachStatus.BLOCKED, error="; ".join(problems)[:2000]):
            report.blocked += 1
        await session.commit()
        return "blocked"

    sender = channels.get(channel)
    if sender is None:
        report.note(f"no {channel.value} channel configured")
        report.deferred += 1
        return "skip"
    if not welcome and not getattr(sender, "cold_outreach", False):
        # A pitch or follow-up through a provider whose policy forbids cold outreach (Resend): it waits, approved,
        # until a provider that allows it (SMTP) is connected.
        report.note(f"{sender.provider} does not allow cold outreach: connect your own mailbox (SMTP) to send "
                    "pitches")
        report.deferred += 1
        return "skip"

    # Everything the send needs is read before the claim commits (the caller's session may expire on commit).
    outbound = _outbound(message, settings)
    touch = message.touch
    claimed = await _claim(session, message_id, now, window)
    await session.commit()  # the claim is durable before anything leaves the machine
    if not claimed:
        state = (await session.execute(select(OutreachMessage.status, OutreachMessage.sent_at).where(
            OutreachMessage.id == message_id))).one_or_none()
        unclaimed = state is not None and state[0] == OutreachStatus.APPROVED and state[1] is None
        return "cap" if unclaimed else "skip"  # still unclaimed: no cap slot was left
    try:
        result = await sender.send(outbound)
    except ChannelError as exc:
        values: dict[str, Any] = {"error": str(exc)[:500]}
        if exc.transient:
            values["sent_at"] = None  # nothing was delivered: the slot is released and a later run retries
        else:
            values["status"] = OutreachStatus.FAILED  # sent_at stays: the attempt keeps its cap slot
            if exc.delivery_unknown:
                values["error"] = f"{DELIVERY_UNKNOWN}: {exc} (not retried; check the provider before re-sending)"[:500]
        await session.execute(update(OutreachMessage).where(OutreachMessage.id == message_id).values(**values)
                              .execution_options(synchronize_session=False))
        await session.commit()
        if exc.transient:
            report.note(f"{sender.provider} temporarily unavailable; remaining messages deferred")
            report.deferred += 1
            return "stop"
        report.failed += 1
        if exc.delivery_unknown:
            report.delivery_unknown += 1
            report.note(f"{sender.provider} delivery unknown for a message (marked FAILED, not retried); "
                        "remaining messages deferred")
            return "stop"
        return "failed"
    except BaseException as exc:
        # Cancelled (shutdown) or crashed while the provider call was in flight: never leave a claim behind that
        # nothing can resolve. Live: FAILED "delivery unknown" (the operator checks the provider and resolves it);
        # a dry run sent nothing, so its claim is simply released.
        settle: dict[str, Any] = ({"status": OutreachStatus.FAILED,
                                   "error": f"{DELIVERY_UNKNOWN}: {INTERRUPTED} ({type(exc).__name__}); check the "
                                            "provider before re-sending"} if live else {"sent_at": None})
        await _settle_claim(session, message_id, settle)
        raise

    sent_status = OutreachStatus.SENT if live and not result.dry_run else OutreachStatus.SENT_DRY_RUN
    await session.execute(update(OutreachMessage).where(OutreachMessage.id == message_id).values(
        status=sent_status, provider=result.provider, provider_message_id=result.provider_message_id,
        dry_run=sent_status == OutreachStatus.SENT_DRY_RUN, error=None).execution_options(synchronize_session=False))
    reason_code = ReasonCode.SENT if sent_status == OutreachStatus.SENT else ReasonCode.SENT_DRY_RUN
    if touch > 1:
        reason_code = ReasonCode.FOLLOW_UP
    try:
        if not welcome:  # the welcome goes to a customer: the lead stays where the payment put it
            await transition(session, lead, LeadState.PITCHED, reason_code,
                             detail={"message_id": message_id, "touch": touch,
                                     "dry_run": sent_status == OutreachStatus.SENT_DRY_RUN})
    except InvalidTransition:  # the lead moved on during the send (for example an opt-out arrived)
        log.info("lead moved during send; message recorded without a state change")
    await session.commit()
    if sent_status == OutreachStatus.SENT:
        report.sent += 1
    else:
        report.sent_dry_run += 1
    report.sent_ids.append(message_id)
    return "sent"


__all__ = [
    "FOLLOWUP_AFTER_DAYS", "LIVE_KEY_SUFFIX", "MAX_TOUCHES", "STALE_CLAIM_AFTER", "STOP_EVENT_KINDS", "SendReport",
    "WARMUP_START", "WARMUP_STEP", "approve", "cancel_pending", "has_stop_event", "idempotency_key",
    "latest_preview", "live_contact_made", "not_welcome", "queue_after_rehearsal", "queue_outreach",
    "release_stale_claims", "rerender",
    "resolve_unknown_delivery", "reverify_pending", "PRACTICE_BACKLOG", "STALE_VERDICT_AFTER", "verdict_age",
    "schedule_followups", "send_due", "sequence_key", "warmup_cap",
]
