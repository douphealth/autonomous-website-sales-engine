"""What the owner records by hand from the dashboard about a conversation that happened outside the engine.

* :func:`record_reply_outcome` closes a "Reply from X" inbox item (a REPLIED lead) with what came of it:

  - ``handled``: the owner answered and now waits for them. The lead goes back to PITCHED ("the conversation went
    quiet", as the state table allows); follow-ups stay stopped, because the reply already is a stop event. A new
    reply from them opens a new inbox item.
  - ``won``: they bought outside Stripe (paid another way, or agreed to pay later). CLOSED, with a PAYMENT
    conversion from the dashboard (no amount), so the "New customer: deliver their website" item opens like for a
    Stripe payment. Unsent pitches are cancelled. No welcome email is queued: the owner is already talking to them.
  - ``not_interested``: DISQUALIFIED and the lead suppressed, so no campaign (autopilot refreshes included)
    pitches them again. Unsent messages are cancelled.
  - ``opted_out``: see :func:`record_opt_out`.

  ``won`` and ``not_interested`` are also accepted for a PITCHED lead (a prospect who answered by phone);
  ``handled`` only for a REPLIED one. With ``before_pitch``, ``not_interested`` is accepted as soon as the business has
  a preview (the owner called it before anything was sent from here). Repeating an outcome changes nothing.
* :func:`record_opt_out` records an unsubscribe request the owner received by hand (a reply in their own inbox, a
  phone call): the lead, its email address and phone, every address the engine wrote to, and the business's own
  email domain when evidenced (:func:`~wse.app.outreach.guards.suppress_contact`) are suppressed, unsent messages
  are cancelled, an OPT_OUT conversion is kept and the lead becomes DISQUALIFIED (OPTED_OUT) when its state allows
  it (a paying customer stays CLOSED but is never emailed again; the welcome email's send checks suppression too).
  It works for a lead in any state, because an opt-out is never refused.

Nothing here commits; the caller does. Notes are kept single-line and short; no secret is involved.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import BusinessLead, Channel, ConversionEvent, ConversionKind, OutreachMessage, SuppressionKind
from ..states import InvalidTransition, LeadState, ReasonCode, can_transition, is_terminal, transition
from . import guards
from .orchestrator import cancel_pending
from .templates import clean

ReplyOutcome = Literal["handled", "won", "not_interested", "opted_out"]
REPLY_OUTCOMES: tuple[str, ...] = ("handled", "won", "not_interested", "opted_out")
SOURCE = "dashboard"
_TARGET = {"handled": LeadState.PITCHED, "won": LeadState.CLOSED, "not_interested": LeadState.DISQUALIFIED}
#: A lead with a preview and nothing sent yet.
BEFORE_PITCH = (LeadState.PREVIEW_BUILT, LeadState.ENRICHED, LeadState.OUTREACH_QUEUED)


class OutcomeNotAllowed(ValueError):
    """The outcome does not fit the lead's state (message is safe to show)."""


@dataclass(frozen=True, slots=True)
class ManualResult:
    """``changed``: whether anything new was recorded; ``state``: the lead's state afterwards."""

    changed: bool
    state: str
    suppressed: int = 0
    cancelled: int = 0


def _detail(outcome: str, note: str | None) -> dict[str, Any]:
    detail: dict[str, Any] = {"outcome": outcome, "by": SOURCE}
    text = clean(note, 500) if note else ""
    if text:
        detail["note"] = text
    return detail


async def _event(session: AsyncSession, event: ConversionEvent) -> bool:
    """Add ``event`` once (by ``external_id``); False when it already exists."""
    if await session.scalar(select(ConversionEvent.id).where(ConversionEvent.external_id == event.external_id)):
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
    except InvalidTransition:  # pragma: no cover - checked on the refreshed state
        return False


async def _suppress_business(session: AsyncSession, lead: BusinessLead, reason: str) -> int:
    """Suppress the lead, its email (and business domain), its phone and every address it was written to, so the
    same business found again in another campaign (a new lead id) is never contacted."""
    suppressed = await guards.suppress_contact(session, lead=lead, address=lead.email, channel=Channel.EMAIL,
                                               reason=reason)
    if lead.phone:
        suppressed += await guards.suppress(session, SuppressionKind.PHONE, lead.phone, reason)
    written = set(await session.scalars(select(OutreachMessage.to_address).where(
        OutreachMessage.lead_id == lead.id, OutreachMessage.channel == Channel.EMAIL).distinct()))
    for address in sorted(a for a in written if a and a.lower() != (lead.email or "").lower()):
        suppressed += await guards.suppress(session, SuppressionKind.EMAIL, address, reason)
    return suppressed


async def record_opt_out(session: AsyncSession, lead: BusinessLead, *, note: str | None = None) -> ManualResult:
    """Record an unsubscribe request received by hand (see the module docstring). Does not commit."""
    reason = "opt_out"
    detail = _detail("opted_out", note)
    suppressed = await _suppress_business(session, lead, reason)
    recorded = await _event(session, ConversionEvent(
        lead_id=lead.id, campaign_id=lead.campaign_id, kind=ConversionKind.OPT_OUT, source=SOURCE,
        external_id=f"manual-opt-out:{lead.id}", intent="OPT_OUT", payload=detail))
    cancelled = await cancel_pending(session, lead.id, reason="opted_out")
    moved = await _move(session, lead, LeadState.DISQUALIFIED, ReasonCode.OPTED_OUT, detail)
    await session.refresh(lead)
    return ManualResult(changed=bool(recorded or moved or suppressed or cancelled), state=str(lead.state),
                        suppressed=suppressed, cancelled=cancelled)


async def record_reply_outcome(session: AsyncSession, lead: BusinessLead, outcome: str, *,
                               note: str | None = None, before_pitch: bool = False) -> ManualResult:
    """Record what came of a reply (see the module docstring). Raises :class:`OutcomeNotAllowed` for an outcome
    that does not fit the lead's state and ``ValueError`` for an unknown outcome. Does not commit."""
    if outcome not in REPLY_OUTCOMES:
        raise ValueError(f"outcome must be one of {', '.join(REPLY_OUTCOMES)}")
    if outcome == "opted_out":
        return await record_opt_out(session, lead, note=note)
    await session.refresh(lead)
    state, target = LeadState(lead.state), _TARGET[outcome]
    if state == target:  # recorded already (or nothing to do)
        return ManualResult(changed=False, state=str(state))
    allowed_from = {LeadState.REPLIED} if outcome == "handled" else {LeadState.REPLIED, LeadState.PITCHED}
    if before_pitch and outcome == "not_interested":
        allowed_from |= set(BEFORE_PITCH)
    if state not in allowed_from or not can_transition(state, target):
        raise OutcomeNotAllowed(f"this business has no reply waiting for an answer (it is {state.value})")
    detail = _detail(outcome, note)
    cancelled = suppressed = 0
    if outcome == "won":
        await _event(session, ConversionEvent(
            lead_id=lead.id, campaign_id=lead.campaign_id, kind=ConversionKind.PAYMENT, source=SOURCE,
            external_id=f"manual-win:{lead.id}", payload={**detail, "manual": True}))
        cancelled = await cancel_pending(session, lead.id, reason="paid")
    elif outcome == "not_interested":
        # Regression: only the lead id was suppressed, so the same business found again by another campaign was
        # pitched again after saying no.
        suppressed = await _suppress_business(session, lead, "not_interested")
        cancelled = await cancel_pending(session, lead.id, reason="not interested")
    moved = await _move(session, lead, target, ReasonCode.MANUAL, detail)
    await session.refresh(lead)
    return ManualResult(changed=moved, state=str(lead.state), suppressed=suppressed, cancelled=cancelled)


__all__ = ["REPLY_OUTCOMES", "ManualResult", "OutcomeNotAllowed", "ReplyOutcome", "record_opt_out",
           "record_reply_outcome"]
