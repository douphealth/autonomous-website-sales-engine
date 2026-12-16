"""Sender-reputation circuit breaker: pause live pitches when recent bounces or spam complaints run high.

Over the last :data:`WINDOW` (7 days), live pitch emails sent are compared with recorded bounces (BOUNCE events,
from the Resend webhook or the pitch mailbox) and spam complaints (suppressions with reason ``complaint``):

* bounces: paused at :data:`BOUNCE_PAUSE_MIN` or more and above :data:`BOUNCE_PAUSE_RATE` (2 %);
* complaints: paused at :data:`COMPLAINT_PAUSE_MIN` or more and above :data:`COMPLAINT_PAUSE_RATE` (0.1 %).

While paused, :func:`wse.app.outreach.orchestrator.send_due` sends no live pitch or follow-up (a paying
customer's welcome email still goes out); the pause lifts by itself as the window moves on, and the owner gets
one alert when it starts. Mailbox providers act on these rates, so a pause protects the sending domain.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..alerts import Alert, notify_after_commit
from ..models import Channel, ConversionEvent, ConversionKind, OutreachMessage, Suppression, SystemState
from ..settings import Settings

WINDOW = timedelta(days=7)
BOUNCE_PAUSE_RATE = 0.02
BOUNCE_PAUSE_MIN = 3
COMPLAINT_PAUSE_RATE = 0.001
COMPLAINT_PAUSE_MIN = 1
PAUSE_STATE_KEY = "send_pause"


@dataclass(frozen=True, slots=True)
class Reputation:
    sent: int
    bounces: int
    complaints: int

    @property
    def pause_reason(self) -> str | None:
        base = max(self.sent, 1)
        if self.complaints >= COMPLAINT_PAUSE_MIN and self.complaints / base > COMPLAINT_PAUSE_RATE:
            return (f"live pitches paused: {self.complaints} spam complaint{'s' if self.complaints != 1 else ''} "
                    f"against {self.sent} pitch emails in 7 days (limit 0.1%)")
        if self.bounces >= BOUNCE_PAUSE_MIN and self.bounces / base > BOUNCE_PAUSE_RATE:
            return (f"live pitches paused: {self.bounces} bounces against {self.sent} pitch emails in 7 days "
                    "(limit 2%)")
        return None


async def recent(session: AsyncSession, now: datetime) -> Reputation:
    since = now - WINDOW
    sent = await session.scalar(select(func.count(OutreachMessage.id)).where(
        OutreachMessage.dry_run.is_(False), OutreachMessage.channel == Channel.EMAIL,
        OutreachMessage.sent_at.is_not(None), OutreachMessage.sent_at >= since)) or 0
    bounces = await session.scalar(select(func.count(ConversionEvent.id)).where(
        ConversionEvent.kind == ConversionKind.BOUNCE, ConversionEvent.created_at >= since)) or 0
    complaints = await session.scalar(select(func.count(Suppression.id)).where(
        Suppression.reason == "complaint", Suppression.created_at >= since)) or 0
    return Reputation(int(sent), int(bounces), int(complaints))


async def pause_reason(session: AsyncSession, settings: Settings, now: datetime) -> str | None:
    """Why live pitches are paused right now, or None. Alerts the owner (once, after the caller commits) when a
    pause starts, and forgets it when the pause lifts."""
    reason = (await recent(session, now)).pause_reason
    row = await session.get(SystemState, PAUSE_STATE_KEY)
    if reason is None:
        if row is not None:
            await session.delete(row)
        return None
    if row is None:
        session.add(SystemState(key=PAUSE_STATE_KEY, value={"since": now.isoformat(), "reason": reason}, version=1,
                                updated_at=now))
        notify_after_commit(session, settings, Alert(
            "send_pause", "Live pitches paused",
            reason[0].upper() + reason[1:] + ". Check the bounced and complaining addresses in the dashboard; "
            "pitches resume by themselves once the 7-day rates are back under the limits."))
    return reason


__all__ = ["BOUNCE_PAUSE_MIN", "BOUNCE_PAUSE_RATE", "COMPLAINT_PAUSE_MIN", "COMPLAINT_PAUSE_RATE", "WINDOW",
           "Reputation", "pause_reason", "recent"]
