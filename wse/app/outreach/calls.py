"""Manual call tasks: the outreach channel for businesses that publish a phone number but no usable email.

Businesses without a website rarely list an email, and cold marketing texts need prior written consent (US TCPA),
so an ENRICHED lead with a phone and no usable email gets an :class:`~wse.app.models.OutreachMessage` with
channel ``call``: a short script for the operator with ``{business_name}``, ``{city}`` and the preview URL, status
QUEUED. The app never dials, texts or sends it anywhere. The operator works the call list and records the outcome
with :func:`record_call_outcome`:

* ``reached`` / ``not_interested``: the call happened; the lead moves to PITCHED.
* ``interested``: PITCHED, then REPLIED, with a ConversionEvent INTENT (``INTERESTED``).
* ``do_not_contact``: phone (and lead) suppression, a ConversionEvent OPT_OUT and DISQUALIFIED (OPTED_OUT).
* ``no_answer``: the task stays QUEUED for another attempt (the attempt count is kept in ``error``).

DRY_RUN and LIVE apply to calls as they do to email: a task created by a dry-run pitch (``dry_run`` true; its
script may carry an ``[OPERATOR BUSINESS NAME]`` placeholder) is a rehearsal and is not worked. A live pitch
(which requires every live gate, operator identity included) re-renders it into a workable task with
:func:`rerender_call_task`. A conversation outcome (reached, interested, not interested) is refused
(:class:`CallNotWorkable`, with the reasons) on a rehearsal task or without the operator identity; any outcome
but "do not contact" is refused for a CANCELLED campaign and while the lead is not OUTREACH_QUEUED/PITCHED or
awaits website re-verification. "No answer" reaches nobody, so it is bookkeeping in either mode; "do not contact"
is always accepted, because an opt-out is never refused.

Call tasks never use a send slot of the daily cap and are never approved or sent by :func:`send_due`. Nothing
here commits; the caller does.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import (
    BusinessLead,
    Campaign,
    CampaignStatus,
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
from ..states import InvalidTransition, LeadState, ReasonCode, can_transition, is_terminal, transition
from . import guards
from .channels import e164
from .errors import OutreachNotEligible
from .orchestrator import cancel_pending, idempotency_key, latest_preview, reverify_pending
from .templates import clean, pitch_context

log = logging.getLogger("wse.app.outreach")

CALL_VARIANT = "call_script"
CALL_PROVIDER = "manual_call"
#: Retry a call that was not answered no sooner than this.
NO_ANSWER_RETRY = timedelta(hours=20)

CALL_SUBJECT = "Call {business_name}"
CALL_SCRIPT = (
    "Call script (manual call; the app never dials):\n\n"
    "\"Hi, is this {business_name}? My name is {sender_name} with {operator_name}. I put together a free preview "
    "of a simple, mobile-friendly website for {business_name} in {city}. It isn't live and it's hidden from "
    "search engines. Could I email you the link so you can take a look? There's no obligation.\"\n\n"
    "Preview link: {preview_url}\n\n"
    "Record the outcome: reached, interested, not interested, no answer, or do not contact.\n"
    "If they ask not to be called again, apologize, confirm it and record \"do not contact\".\n"
)


class CallOutcome(StrEnum):
    REACHED = "reached"
    NO_ANSWER = "no_answer"
    INTERESTED = "interested"
    NOT_INTERESTED = "not_interested"
    DO_NOT_CONTACT = "do_not_contact"


#: Outcomes after which the call counts as made (the task is closed with status SENT).
CONNECTED = frozenset({CallOutcome.REACHED, CallOutcome.INTERESTED, CallOutcome.NOT_INTERESTED,
                       CallOutcome.DO_NOT_CONTACT})
#: Outcomes that record a pitch conversation: only on a workable task (live, with the operator's identity).
CONVERSATIONS = frozenset({CallOutcome.REACHED, CallOutcome.INTERESTED, CallOutcome.NOT_INTERESTED})
_ATTEMPTS = re.compile(r"no answer \((\d+) attempts?\)")


def call_address(phone: str | None) -> str | None:
    """E.164 for a NANP number, else the trimmed number as listed (None when there is no phone)."""
    formatted = e164(phone)
    if formatted:
        return formatted
    raw = clean(phone, 64)
    return raw if sum(ch.isdigit() for ch in raw) >= 7 else None


def render_call_script(preview_url: str, business_name: str, city: str, settings: Settings) -> tuple[str, str]:
    """(subject, body) of a call task."""
    operator = clean(settings.operator_business_name, 200) or "[OPERATOR BUSINESS NAME]"
    fields = {"business_name": business_name, "city": city, "preview_url": preview_url,
              "operator_name": operator, "sender_name": clean(settings.operator_sender_name, 120) or operator}
    return CALL_SUBJECT.format_map(fields)[:200], CALL_SCRIPT.format_map(fields)


async def queue_call_task(session: AsyncSession, lead: BusinessLead, settings: Settings, *,
                          now: datetime | None = None) -> OutreachMessage:
    """Create the call task for an ENRICHED lead and move it to OUTREACH_QUEUED. Idempotent; does not commit.

    Raises :class:`OutreachNotEligible` (state, reverify_pending, no_contact, no_address, suppressed,
    duplicate_sequence, no_preview, concurrent_update). ``suppressed`` and ``duplicate_sequence`` move the lead to
    DISQUALIFIED in the session first (as email outreach does).
    """
    now = now or utcnow()
    await session.refresh(lead)
    key = idempotency_key(lead.id, Channel.CALL, 1)
    existing = await session.scalar(select(OutreachMessage).where(OutreachMessage.idempotency_key == key))
    if existing is not None:
        return existing
    if lead.state != LeadState.ENRICHED:
        raise OutreachNotEligible("state", f"lead is {lead.state}, expected ENRICHED")
    if reverify_pending(lead):
        raise OutreachNotEligible("reverify_pending", "a new listing withdrew the website claim; re-check first")
    if lead.reason_code == ReasonCode.NO_CONTACT:
        raise OutreachNotEligible("no_contact")
    address = call_address(lead.phone)
    if address is None:
        raise OutreachNotEligible("no_address", "no phone number to call")
    hit = await guards.suppression_hit(session, lead_id=lead.id, phone=address)
    if hit is not None:
        await transition(session, lead, LeadState.DISQUALIFIED, ReasonCode.SUPPRESSED,
                         detail={"suppression": hit.value, "channel": Channel.CALL.value})
        raise OutreachNotEligible("suppressed")
    if await guards.active_sequence_conflict(session, lead, address, Channel.CALL, live_only=False) is not None:
        await transition(session, lead, LeadState.DISQUALIFIED, ReasonCode.DUPLICATE,
                         detail={"duplicate_sequence": True, "channel": Channel.CALL.value})
        raise OutreachNotEligible("duplicate_sequence", "another lead already has a call task for this number")
    preview = await latest_preview(session, lead.id)
    if preview is None:
        raise OutreachNotEligible("no_preview", "no QA-passed preview for this lead")
    ctx = pitch_context(lead, preview, settings, no_site_verified=False)
    subject, body = render_call_script(ctx.preview_url, ctx.business_name, ctx.city, settings)
    message_id = new_id()
    moved = await transition(session, lead, LeadState.OUTREACH_QUEUED, ReasonCode.QUEUED,
                             detail={"message_id": message_id, "channel": Channel.CALL.value,
                                     "variant": CALL_VARIANT})
    if not moved:
        existing = await session.scalar(select(OutreachMessage).where(OutreachMessage.idempotency_key == key))
        if existing is not None:
            return existing
        raise OutreachNotEligible("concurrent_update", "the lead changed while queueing; retry")
    message = OutreachMessage(
        id=message_id, lead_id=lead.id, campaign_id=lead.campaign_id, channel=Channel.CALL, to_address=address,
        subject=subject, body=body, variant=CALL_VARIANT, touch=1, status=OutreachStatus.QUEUED,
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


async def rerender_call_task(session: AsyncSession, message_id: str, settings: Settings, *,
                             now: datetime | None = None) -> OutreachMessage:
    """Re-render an open call task with the current settings (operator identity, preview URL) and mark it for the
    current mode, for example when a live pitch turns a dry-run rehearsal task into a workable one. Keeps its id
    and attempt notes. Raises :class:`OutreachNotEligible` (missing, not_call, not_pending, state,
    reverify_pending, suppressed, no_preview). Does not commit."""
    now = now or utcnow()
    message = await session.get(OutreachMessage, message_id, populate_existing=True)
    if message is None:
        raise OutreachNotEligible("missing")
    if Channel(message.channel) != Channel.CALL:
        raise OutreachNotEligible("not_call", "only call tasks are re-rendered here")
    if message.status != OutreachStatus.QUEUED:
        raise OutreachNotEligible("not_pending", f"the call task is {message.status}")
    lead = await session.get(BusinessLead, message.lead_id, populate_existing=True)
    if lead is None or lead.state != LeadState.OUTREACH_QUEUED:
        raise OutreachNotEligible("state", "the lead is not OUTREACH_QUEUED")
    if reverify_pending(lead):
        raise OutreachNotEligible("reverify_pending", "a new listing withdrew the website claim; re-check first")
    if await guards.suppression_hit(session, lead_id=lead.id, phone=message.to_address) is not None:
        raise OutreachNotEligible("suppressed")
    preview = await latest_preview(session, lead.id)
    if preview is None:
        raise OutreachNotEligible("no_preview", "no QA-passed preview for this lead")
    ctx = pitch_context(lead, preview, settings, no_site_verified=False)
    message.subject, message.body = render_call_script(ctx.preview_url, ctx.business_name, ctx.city, settings)
    message.dry_run = settings.dry_run
    if not _attempts(message.error):  # keep "no answer (n attempts)" notes and their retry time
        message.error = None
        message.scheduled_at = now
    await session.flush()
    return message


class CallNotWorkable(OutreachNotEligible):
    """A call outcome that cannot be recorded now; ``problems`` lists why (human-readable, secret-free)."""

    def __init__(self, reason: str, message: str | None = None, *, problems: list[str] | None = None) -> None:
        super().__init__(reason, message)
        self.problems = list(problems or [message or reason])


async def _check_workable(session: AsyncSession, message: OutreachMessage, lead: BusinessLead | None,
                          settings: Settings, *, conversation: bool) -> None:
    if conversation:  # somebody was spoken to: only on a live task that carries the operator's real identity
        problems = call_task_problems(message, settings)
        if problems:
            raise CallNotWorkable("not_workable", "; ".join(problems), problems=problems)
    campaign = await session.get(Campaign, message.campaign_id) if message.campaign_id else None
    if campaign is not None and campaign.status == CampaignStatus.CANCELLED:
        raise CallNotWorkable("campaign_cancelled", "the campaign is cancelled; resume it to work its call list")
    if lead is None or lead.state not in (LeadState.OUTREACH_QUEUED, LeadState.PITCHED):
        raise CallNotWorkable("lead_state", f"the lead is {lead.state if lead is not None else 'gone'}; this call "
                                            "task is no longer workable")
    if reverify_pending(lead):
        raise CallNotWorkable("reverify_pending", "a new listing says this business may have a website; wait for "
                                                  "the re-check before calling")


def call_task_problems(message: OutreachMessage, settings: Settings) -> list[str]:
    """Why this call task may not be worked yet (empty: it may). Human-readable, secret-free."""
    problems: list[str] = []
    if message.dry_run:
        problems.append("this call task comes from a dry-run pitch (a rehearsal): run a live pitch to turn it into "
                        "a workable call with your operator identity")
    problems += [f"set {name.replace(' missing', '')} before calling businesses"
                 for name in guards.operator_problems(settings)]
    if "[OPERATOR" in (message.body or ""):
        problems.append("the call script still has an operator placeholder: re-render it with a live pitch")
    return problems


def _attempts(error: str | None) -> int:
    match = _ATTEMPTS.search(error or "")
    return int(match.group(1)) if match else 0


async def _event(session: AsyncSession, event: ConversionEvent) -> bool:
    if event.external_id and await session.scalar(
            select(ConversionEvent.id).where(ConversionEvent.external_id == event.external_id)) is not None:
        return False
    try:
        async with session.begin_nested():
            session.add(event)
    except IntegrityError:
        return False
    return True


async def _move(session: AsyncSession, lead: BusinessLead, to: LeadState, reason: ReasonCode,
                detail: dict[str, Any]) -> bool:
    await session.refresh(lead)
    if is_terminal(lead.state) or not can_transition(lead.state, to):
        return False
    try:
        return await transition(session, lead, to, reason, detail=detail)
    except InvalidTransition:  # pragma: no cover - can_transition was checked on the refreshed state
        return False


async def record_call_outcome(session: AsyncSession, message_id: str, outcome: CallOutcome | str, settings: Settings,
                              *, note: str | None = None, now: datetime | None = None) -> OutreachMessage:
    """Record what happened on a call task (see the module docstring). Does not commit.

    Raises ``LookupError`` for an unknown message and :class:`CallNotWorkable` (an :class:`OutreachNotEligible`:
    ``not_call`` for another channel, ``closed`` for a task whose outcome was already recorded, ``not_workable``
    with ``problems`` for a rehearsal task or a missing operator identity, ``campaign_cancelled``, ``lead_state``,
    ``reverify_pending``) otherwise. "do not contact" is accepted for any open task.
    """
    now = now or utcnow()
    result = CallOutcome(outcome)
    message = await session.get(OutreachMessage, message_id, populate_existing=True)
    if message is None:
        raise LookupError(message_id)
    if Channel(message.channel) != Channel.CALL:
        raise CallNotWorkable("not_call", "only call tasks take a call outcome")
    if message.status != OutreachStatus.QUEUED:
        raise CallNotWorkable("closed", f"the call task is {message.status}")
    lead = await session.get(BusinessLead, message.lead_id, populate_existing=True)
    if result is not CallOutcome.DO_NOT_CONTACT:
        await _check_workable(session, message, lead, settings, conversation=result in CONVERSATIONS)
    note_text = clean(note, 500) if note else None
    detail: dict[str, Any] = {"message_id": message.id, "channel": Channel.CALL.value, "call_outcome": result.value}
    if note_text:
        detail["note"] = note_text

    if result is CallOutcome.NO_ANSWER:
        attempts = _attempts(message.error) + 1
        message.error = f"no answer ({attempts} attempt{'s' if attempts > 1 else ''}); call again"
        message.scheduled_at = now + NO_ANSWER_RETRY
        await session.flush()
        return message

    message.status = OutreachStatus.SENT
    message.sent_at = now
    message.provider = CALL_PROVIDER
    message.dry_run = False  # the operator really called
    message.error = None
    await session.flush()
    if lead is None:
        return message
    if result is CallOutcome.DO_NOT_CONTACT:
        await _event(session, ConversionEvent(
            lead_id=lead.id, campaign_id=lead.campaign_id, kind=ConversionKind.OPT_OUT, source="call",
            external_id=f"call:{message.id}:{result.value}", intent="OPT_OUT",
            payload={"channel": Channel.CALL.value, "message_id": message.id, **({"note": note_text} if note_text
                                                                                  else {})}))
        await guards.suppress(session, SuppressionKind.PHONE, message.to_address, "call_do_not_contact")
        await guards.suppress(session, SuppressionKind.LEAD, lead.id, "call_do_not_contact")
        await cancel_pending(session, lead.id, reason="opted_out")
        await _move(session, lead, LeadState.DISQUALIFIED, ReasonCode.OPTED_OUT, detail)
        log.info("call outcome recorded: %s", result.value)
        return message

    await session.refresh(lead)
    if lead.state in (LeadState.OUTREACH_QUEUED, LeadState.PITCHED):  # never back from REPLIED or CLOSED
        reason = ReasonCode.SENT if lead.state == LeadState.OUTREACH_QUEUED else ReasonCode.FOLLOW_UP
        await _move(session, lead, LeadState.PITCHED, reason, detail)
    if result is CallOutcome.INTERESTED:
        await _event(session, ConversionEvent(
            lead_id=lead.id, campaign_id=lead.campaign_id, kind=ConversionKind.INTENT, source="call",
            external_id=f"call:{message.id}:{result.value}", intent="INTERESTED",
            payload={"channel": Channel.CALL.value, "message_id": message.id, **({"note": note_text} if note_text
                                                                                  else {})}))
        await _move(session, lead, LeadState.REPLIED, ReasonCode.REPLY_INTERESTED, detail)
    log.info("call outcome recorded: %s", result.value)
    return message


__all__ = ["CALL_PROVIDER", "CALL_SCRIPT", "CALL_VARIANT", "CONNECTED", "CONVERSATIONS", "CallNotWorkable",
           "CallOutcome", "NO_ANSWER_RETRY", "call_address", "call_task_problems", "queue_call_task",
           "record_call_outcome", "render_call_script", "rerender_call_task"]
