"""The supervised pilot's report (docs/PILOT_PLAN.md): what really happened, with its uncertainty.

Only live activity counts: practice-mode (dry-run) sends, test-mode payments and the self-test never enter it. For
each channel the cohort is the businesses that received a live first touch (an email that was sent, or a call that
was made); every later stage is counted per business, with a 95% Wilson interval, so 1 reply in 50 reads as
"0.4% to 10.5%", not "2%". The owner's own time (:func:`record_owner_time`, logged per lead) and paid-call spend
(the spend ledger) give the cost per positive reply. :data:`STOP_RULES` are the rules agreed before the first send;
the report says which one applies but changes nothing by itself.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..stats import wilson
from .insights import payment_mode
from .models import (
    BusinessLead,
    Channel,
    ConversionEvent,
    ConversionKind,
    OutreachMessage,
    OutreachStatus,
    SpendEntry,
    Suppression,
    SuppressionKind,
    new_id,
)
from .spend import COUNTED

MAX_MINUTES = 240
POSITIVE_INTENTS = ("INTERESTED", "QUESTIONS")
STOP_RULES = {
    "bounces_in_first_20": 2,  # more than this many bounces in the first 20 live emails: stop
    "complaints": 0,  # more than this many spam complaints: stop
    "minutes_per_positive_reply": 60,  # more owner time than this per positive reply: stop
}


async def record_owner_time(session: AsyncSession, lead: BusinessLead, minutes: int, *,
                            note: str | None = None) -> ConversionEvent:
    """Log ``minutes`` (1 to :data:`MAX_MINUTES`) the owner spent on ``lead``: replying, calling, building. Does not
    commit."""
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_MINUTES:
        raise ValueError(f"minutes must be a whole number from 1 to {MAX_MINUTES}")
    event = ConversionEvent(lead_id=lead.id, campaign_id=lead.campaign_id, kind=ConversionKind.OWNER_TIME,
                            source="owner", external_id=f"time:{new_id()}",
                            payload={"minutes": minutes, **({"note": note.strip()[:500]} if note and note.strip()
                                                             else {})})
    session.add(event)
    return event


def _rate(k: int, n: int) -> dict[str, Any]:
    low, high = wilson(k, n)
    return {"count": k, "of": n, "rate": round(k / n, 4) if n else None,
            "ci95": [round(low, 4), round(high, 4)] if n else None}


async def _cohort(session: AsyncSession, channel: Channel, campaigns: Sequence[str]) -> set[str]:
    stmt = select(OutreachMessage.lead_id).distinct().where(
        OutreachMessage.channel == channel, OutreachMessage.touch == 1, OutreachMessage.dry_run.is_(False),
        OutreachMessage.status == OutreachStatus.SENT)
    if campaigns:
        stmt = stmt.where(OutreachMessage.campaign_id.in_(campaigns))
    return {str(x) for x in await session.scalars(stmt)}


async def _leads_with(session: AsyncSession, leads: set[str], kinds: Iterable[ConversionKind], *,
                      intents: Sequence[str] = (), source: str | None = None) -> set[str]:
    if not leads:
        return set()
    stmt = select(ConversionEvent.lead_id).distinct().where(ConversionEvent.lead_id.in_(leads),
                                                         ConversionEvent.kind.in_(list(kinds)))
    if intents:
        stmt = stmt.where(ConversionEvent.intent.in_(list(intents)))
    if source is not None:
        stmt = stmt.where(ConversionEvent.source == source)
    return {str(x) for x in await session.scalars(stmt)}


async def _paid(session: AsyncSession, leads: set[str]) -> set[str]:
    if not leads:
        return set()
    rows = await session.execute(select(ConversionEvent.lead_id, ConversionEvent.payload).where(
        ConversionEvent.lead_id.in_(leads), ConversionEvent.kind == ConversionKind.PAYMENT))
    return {str(lead) for lead, payload in rows if payment_mode(payload) in ("live", "manual")}


async def _minutes(session: AsyncSession, leads: set[str]) -> int:
    if not leads:
        return 0
    payloads = await session.scalars(select(ConversionEvent.payload).where(
        ConversionEvent.lead_id.in_(leads), ConversionEvent.kind == ConversionKind.OWNER_TIME))
    return sum(int(p.get("minutes") or 0) for p in payloads if isinstance(p, dict))


async def _first_bounces(session: AsyncSession, campaigns: Sequence[str], first: int = 20) -> tuple[int, int]:
    stmt = (select(OutreachMessage.lead_id).where(
        OutreachMessage.channel == Channel.EMAIL, OutreachMessage.dry_run.is_(False),
        OutreachMessage.status == OutreachStatus.SENT, OutreachMessage.touch == 1)
        .order_by(OutreachMessage.sent_at, OutreachMessage.id).limit(first))
    if campaigns:
        stmt = stmt.where(OutreachMessage.campaign_id.in_(campaigns))
    leads = {str(x) for x in await session.scalars(stmt)}
    return len(leads), len(await _leads_with(session, leads, [ConversionKind.BOUNCE]))


async def pilot_report(session: AsyncSession, *, campaigns: Sequence[str] = ()) -> dict[str, Any]:
    """The report (see the module docstring); ``campaigns`` limits it to those campaign ids."""
    channels: dict[str, Any] = {}
    every: set[str] = set()
    positive_all: set[str] = set()
    for channel in (Channel.EMAIL, Channel.CALL):
        cohort = await _cohort(session, channel, campaigns)
        every |= cohort
        n = len(cohort)
        positive = (await _leads_with(session, cohort, [ConversionKind.REPLY, ConversionKind.INTENT],
                                      intents=POSITIVE_INTENTS))
        positive_all |= positive
        stages: dict[str, Any] = {}
        if channel == Channel.EMAIL:
            bounced = await _leads_with(session, cohort, [ConversionKind.BOUNCE])
            stages["bounced"] = _rate(len(bounced), n)
            stages["viewed_preview"] = _rate(len(await _leads_with(session, cohort, [ConversionKind.PREVIEW_VIEW])), n)
            stages["replied"] = _rate(len(await _leads_with(session, cohort, [ConversionKind.REPLY])), n)
        stages["positive"] = _rate(len(positive), n)
        stages["opted_out"] = _rate(len(await _leads_with(session, cohort, [ConversionKind.OPT_OUT])), n)
        stages["checkout_started"] = _rate(len(await _leads_with(session, cohort,
                                                                 [ConversionKind.CHECKOUT_STARTED])), n)
        stages["paid"] = _rate(len(await _paid(session, cohort)), n)
        channels[channel.value] = {"first_touches": n, **stages}

    minutes = await _minutes(session, every)
    spend_stmt = select(func.coalesce(func.sum(SpendEntry.amount_usd), 0.0)).where(SpendEntry.status.in_(COUNTED))
    if campaigns:
        spend_stmt = spend_stmt.where(SpendEntry.campaign_id.in_(campaigns))
    spend = float(await session.scalar(spend_stmt) or 0.0)
    complaints = int(await session.scalar(select(func.count()).select_from(Suppression).where(
        Suppression.reason == "complaint", Suppression.kind == SuppressionKind.EMAIL)) or 0)
    sent_first, bounced_first = await _first_bounces(session, campaigns)
    n_positive = len(positive_all)
    per_positive = round(minutes / n_positive, 1) if n_positive else None

    stops: list[str] = []
    if bounced_first > STOP_RULES["bounces_in_first_20"]:
        stops.append(f"{bounced_first} bounces in the first {sent_first} live emails (limit "
                     f"{STOP_RULES['bounces_in_first_20']})")
    if complaints > STOP_RULES["complaints"]:
        stops.append(f"{complaints} spam complaint{'s' if complaints != 1 else ''}")
    if per_positive is not None and per_positive > STOP_RULES["minutes_per_positive_reply"]:
        stops.append(f"{per_positive} owner minutes per positive reply (limit "
                     f"{STOP_RULES['minutes_per_positive_reply']})")
    email = channels[Channel.EMAIL.value]
    paid_total = email["paid"]["count"] + channels[Channel.CALL.value]["paid"]["count"]
    if stops:
        decision = "stop: " + "; ".join(stops)
    elif email["first_touches"] < 50:
        decision = f"keep going: {email['first_touches']} of 50 first emails sent, too few to decide"
    elif paid_total or email["positive"]["count"] >= 3:
        decision = "expand: 3+ positive replies or a sale from 50 emails"
    elif email["positive"]["count"] >= 1:
        decision = "run 50 more with the same offer and segment"
    else:
        decision = "stop this arm, or change one thing (the offer) and run 50 more once"
    return {"live_only": True, "campaigns": list(campaigns), "channels": channels, "owner_minutes": minutes,
            "spend_usd": round(spend, 2), "positive_replies": n_positive,
            "minutes_per_positive_reply": per_positive,
            "spend_per_positive_reply_usd": round(spend / n_positive, 2) if n_positive else None,
            "complaints": complaints, "stop_rules": STOP_RULES, "decision": decision}


__all__ = ["MAX_MINUTES", "STOP_RULES", "pilot_report", "record_owner_time"]
